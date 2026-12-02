"""Documento persistido de uma sessão do painel (T-PZ-SESS, contrato v2 §1 e §3): canonização, MAC, validação e filtro da carga.

Puro (só biblioteca padrão), sem I/O e sem relógio: quem chama passa o ``now_ms``. O documento v=1 nunca leva o id ou o token cru da
sessão, cookie, token do Discord, IP ou user-agent: o ``_id`` é o SHA-256 em hexadecimal do id (cookie) ou do token (API).

O MAC (C4) é HMAC-SHA256 em hexadecimal sobre a forma canônica do documento **sem** ``mac`` e **sem** ``expires_at`` (o Mongo trunca
datas em milissegundos; o ``expires_at`` só serve ao índice TTL e é recalculado a cada gravação). A conferência usa
``hmac.compare_digest`` e roda **antes** de qualquer campo ser lido para decidir algo.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Container, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Optional

RECORD_VERSION = 1
MAX_DOCUMENT_BYTES = 128 * 1024
FUTURE_SKEW_MS = (
    60_000  # created_ms ou last_seen_ms mais de 60 s no futuro: o relógio voltou, a sessão conta como expirada
)
KIND_COOKIE = "cookie"
KIND_API = "api"
MAC_FIELD = "mac"
EXPIRES_FIELD = "expires_at"
SIGNED_FIELDS = frozenset(
    {
        "_id",
        "v",
        "kind",
        "key_fingerprint",
        "user",
        "guilds",
        "member_guild_ids",
        "created_ms",
        "last_seen_ms",
        "consented_ms",
    }
)
USER_FIELDS = frozenset({"id", "username", "global_name", "avatar"})
GUILD_FIELDS = frozenset({"id", "name", "icon", "owner", "permissions"})
MAX_ID_CHARS = 128  # um ``_id`` ilegível maior que isto nem é apagado pelo filtro (lixo; o TTL ou a purga cuidam)

# Motivos de descarte na carga (só a contagem por motivo vai ao log)
REASON_FORMAT = "format"
REASON_SIZE = "size"
REASON_MAC = "mac"
REASON_VERSION = "version"
REASON_EXPIRED = "expired"
REASON_FUTURE = "future"
REASON_REVOKED = "revoked"
REASON_OVERFLOW = "overflow"

_HEX64 = re.compile(r"[0-9a-f]{64}", re.ASCII)
_DECIMAL = re.compile(r"[0-9]{1,20}", re.ASCII)


class RecordError(ValueError):
    """Registro fora do formato v=1 ou maior que o teto: a sessão não é gravada (segue só em memória)."""


def session_hash(raw: str) -> str:
    """O ``_id`` de um id de cookie ou token da API: SHA-256 em hexadecimal (nunca o valor cru)."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def canonical(unsigned: Mapping[str, Any]) -> bytes:
    """A forma canônica fixada no contrato (C4); ``ValueError``/``TypeError`` para o que não é JSON estrito."""
    return json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode(
        "ascii"
    )


def _mac(key: bytes, body: bytes) -> str:
    return hmac.new(key, body, hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------------------------- tipos estritos


def _is_int(value: object) -> bool:
    return type(value) is int  # ``bool`` nunca passa como ``int``


def _is_decimal(value: object) -> bool:
    return isinstance(value, str) and _DECIMAL.fullmatch(value) is not None


def _is_opt_text(value: object) -> bool:
    return value is None or isinstance(value, str)


def _valid_user(user: object) -> bool:
    return (
        isinstance(user, dict)
        and set(user) == USER_FIELDS
        and _is_decimal(user["id"])
        and isinstance(user["username"], str)
        and _is_opt_text(user["global_name"])
        and _is_opt_text(user["avatar"])
    )


def _valid_guild(guild: object) -> bool:
    return (
        isinstance(guild, dict)
        and set(guild) == GUILD_FIELDS
        and _is_decimal(guild["id"])
        and isinstance(guild["name"], str)
        and _is_opt_text(guild["icon"])
        and type(guild["owner"]) is bool
        and _is_decimal(guild["permissions"])
    )


def _valid_kind(doc: Mapping[str, Any]) -> bool:
    """``api`` exige ``key_fingerprint`` (64 hex); ``cookie`` a proíbe (``null``)."""
    fingerprint = doc["key_fingerprint"]
    if doc["kind"] == KIND_API:
        return isinstance(fingerprint, str) and _HEX64.fullmatch(fingerprint) is not None
    return doc["kind"] == KIND_COOKIE and fingerprint is None


def _valid_times(doc: Mapping[str, Any]) -> bool:
    created, last_seen, consented = doc["created_ms"], doc["last_seen_ms"], doc["consented_ms"]
    if not (_is_int(created) and _is_int(last_seen) and 0 <= created <= last_seen):
        return False
    return consented is None or (_is_int(consented) and consented >= created)


def _valid_shape(doc: Mapping[str, Any]) -> bool:
    """Campos exatos, ``v`` inteiro, tipos estritos e coerência de ``kind`` com ``key_fingerprint``."""
    if set(doc) != SIGNED_FIELDS:
        return False
    if not (isinstance(doc["_id"], str) and _HEX64.fullmatch(doc["_id"])):
        return False
    guilds, members = doc["guilds"], doc["member_guild_ids"]
    return (
        _is_int(doc["v"])
        and _valid_kind(doc)
        and _valid_user(doc["user"])
        and isinstance(guilds, list)
        and all(_valid_guild(guild) for guild in guilds)
        and isinstance(members, list)
        and all(_is_decimal(guild_id) for guild_id in members)
        and _valid_times(doc)
    )


# ---------------------------------------------------------------------------------------------- registro e gravação


@dataclass(frozen=True)
class SessionRecord:
    """O que a sessão guarda, já nos tipos do documento (ids em texto decimal, tempos em ms epoch inteiros)."""

    id_hash: str
    kind: str
    key_fingerprint: Optional[str]
    user: Mapping[str, Any]
    guilds: tuple[Mapping[str, Any], ...]
    member_guild_ids: tuple[str, ...]
    created_ms: int
    last_seen_ms: int
    consented_ms: Optional[int] = None

    @property
    def user_id(self) -> str:
        return str(self.user["id"])

    def unsigned(self) -> dict[str, Any]:
        return {
            "_id": self.id_hash,
            "v": RECORD_VERSION,
            "kind": self.kind,
            "key_fingerprint": self.key_fingerprint,
            "user": dict(self.user),
            "guilds": [dict(guild) for guild in self.guilds],
            "member_guild_ids": sorted(self.member_guild_ids),
            "created_ms": self.created_ms,
            "last_seen_ms": self.last_seen_ms,
            "consented_ms": self.consented_ms,
        }


def seal(record: SessionRecord, key: bytes) -> dict[str, Any]:
    """O documento assinado, sem ``expires_at`` (quem grava o acrescenta). ``RecordError`` se o registro não é v=1 válido ou
    passa do teto de 128 KiB."""
    unsigned = record.unsigned()
    if not _valid_shape(unsigned):
        raise RecordError("registro fora do formato v=1")
    body = canonical(unsigned)
    if len(body) > MAX_DOCUMENT_BYTES:
        raise RecordError("registro maior que o teto")
    return {**unsigned, MAC_FIELD: _mac(key, body)}


def expires_ms(created_ms: int, last_seen_ms: int, ttl_ms: int, idle_ms: int) -> int:
    """Quando o documento deixa de valer (o menor entre o fim do TTL e o da ociosidade): o índice TTL do Mongo o apaga depois."""
    return min(created_ms + ttl_ms, last_seen_ms + idle_ms)


# ---------------------------------------------------------------------------------------------- leitura


def is_expired(created_ms: int, last_seen_ms: int, now_ms: int, ttl_ms: int, idle_ms: int) -> bool:
    """Venceu pelo TTL ou pela ociosidade pela configuração **atual** (o tempo fora do ar conta como ociosidade, D4)."""
    return now_ms - created_ms >= ttl_ms or now_ms - last_seen_ms > idle_ms


def is_from_future(created_ms: int, last_seen_ms: int, now_ms: int) -> bool:
    """C3: um instante mais de 60 s à frente do relógio atual só existe se o relógio voltou; conta como expirada."""
    return max(created_ms, last_seen_ms) > now_ms + FUTURE_SKEW_MS


def verify(raw: object, key: bytes) -> tuple[Optional[dict[str, Any]], str]:
    """Confere o MAC (antes de qualquer decisão por campo) e depois versão e formato.

    Devolve ``(documento sem mac nem expires_at, "")`` ou ``(None, motivo)``.
    """
    if not isinstance(raw, dict):
        return None, REASON_FORMAT
    mac = raw.get(MAC_FIELD)
    if not (isinstance(mac, str) and _HEX64.fullmatch(mac)):
        return None, REASON_MAC
    unsigned = {name: value for name, value in raw.items() if name not in (MAC_FIELD, EXPIRES_FIELD)}
    try:
        body = canonical(unsigned)
    except TypeError, ValueError:
        return None, REASON_FORMAT
    if len(body) > MAX_DOCUMENT_BYTES:
        return None, REASON_SIZE
    if not hmac.compare_digest(mac, _mac(key, body)):
        return None, REASON_MAC
    if unsigned.get("v") != RECORD_VERSION:
        return None, REASON_VERSION
    if not _valid_shape(unsigned):
        return None, REASON_FORMAT
    return unsigned, ""


def record_of(doc: Mapping[str, Any]) -> SessionRecord:
    """O registro de um documento já conferido por ``verify``."""
    return SessionRecord(
        id_hash=doc["_id"],
        kind=doc["kind"],
        key_fingerprint=doc["key_fingerprint"],
        user=dict(doc["user"]),
        guilds=tuple(dict(guild) for guild in doc["guilds"]),
        member_guild_ids=tuple(doc["member_guild_ids"]),
        created_ms=doc["created_ms"],
        last_seen_ms=doc["last_seen_ms"],
        consented_ms=doc["consented_ms"],
    )


def check(raw: object, key: bytes, *, now_ms: int, ttl_ms: int, idle_ms: int) -> tuple[Optional[SessionRecord], str]:
    """Um documento da carga: ``(registro, "")`` se vale agora, ou ``(None, motivo)`` para descartar e apagar."""
    doc, reason = verify(raw, key)
    if doc is None:
        return None, reason
    created, last_seen = doc["created_ms"], doc["last_seen_ms"]
    if is_from_future(created, last_seen, now_ms):
        return None, REASON_FUTURE
    if is_expired(created, last_seen, now_ms, ttl_ms, idle_ms):
        return None, REASON_EXPIRED
    return record_of(doc), ""


def raw_id(raw: object) -> Optional[str]:
    """O ``_id`` de um documento qualquer, só para apagá-lo (texto curto; outro tipo = ``None``)."""
    if isinstance(raw, dict):
        value = raw.get("_id")
        if isinstance(value, str) and 0 < len(value) <= MAX_ID_CHARS:
            return value
    return None


@dataclass(frozen=True)
class LoadResult:
    kept: tuple[SessionRecord, ...]  # do menos para o mais recente (a ordem de inserção na memória)
    discard_ids: tuple[str, ...]  # a apagar do banco
    counts: Mapping[str, int]  # motivo -> quantos (só isto vai ao log)


def select_for_load(
    docs: Iterable[object],
    key: bytes,
    *,
    now_ms: int,
    ttl_ms: int,
    idle_ms: int,
    limit: int,
    revoked_ids: Container[str] = frozenset(),
    revoked_users: Container[str] = frozenset(),
) -> LoadResult:
    """O filtro da carga (§3): MAC, formato, prazo e revogação pré-``ready`` (por hash ou por usuário); passar do teto também
    descarta. Todo descarte com ``_id`` legível vai para ``discard_ids``."""
    kept: list[SessionRecord] = []
    discard: list[str] = []
    counts: dict[str, int] = {}
    for raw in docs:
        record, reason = check(raw, key, now_ms=now_ms, ttl_ms=ttl_ms, idle_ms=idle_ms)
        if record is not None and (record.id_hash in revoked_ids or record.user_id in revoked_users):
            record, reason = None, REASON_REVOKED
        if record is not None and len(kept) >= limit:
            record, reason = None, REASON_OVERFLOW
        if record is None:
            counts[reason] = counts.get(reason, 0) + 1
            doc_id = raw_id(raw)
            if doc_id is not None:
                discard.append(doc_id)
            continue
        kept.append(record)
    kept.sort(key=lambda item: (item.last_seen_ms, item.created_ms))
    return LoadResult(tuple(kept), tuple(discard), counts)
