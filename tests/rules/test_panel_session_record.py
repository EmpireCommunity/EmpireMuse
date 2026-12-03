"""Documento persistido da sessão do painel (T-PZ-SESS, contrato v2 §1 e §5 teste 3): MAC (C4), formato, época (C6) e filtro da carga."""

from datetime import UTC, datetime

import pytest

from empiremuse.panel.session_persistence import session_key
from empiremuse.rules.erasure import consent_is_recent, login_is_recent
from empiremuse.rules.panel_session_record import (
    EXPIRES_FIELD,
    FUTURE_SKEW_MS,
    KIND_API,
    KIND_COOKIE,
    MAX_DOCUMENT_BYTES,
    REASON_EXPIRED,
    REASON_FORMAT,
    REASON_FUTURE,
    REASON_MAC,
    REASON_OVERFLOW,
    REASON_REVOKED,
    REASON_SIZE,
    REASON_VERSION,
    RecordError,
    SessionRecord,
    _mac,
    canonical,
    check,
    seal,
    select_for_load,
    session_hash,
)

pytestmark = pytest.mark.critical

KEY = session_key("s" * 64, 1)
FP = "f" * 64
NOW = 1_764_633_600_000
TTL = 12 * 3600 * 1000
IDLE = 60 * 60 * 1000


def record(**changes) -> SessionRecord:
    base = dict(
        id_hash=session_hash("token-cru"),
        kind=KIND_API,
        key_fingerprint=FP,
        user={"id": "1001", "username": "alice", "global_name": "Alice", "avatar": None},
        guilds=({"id": "1", "name": "Servidor", "icon": None, "owner": True, "permissions": "8"},),
        member_guild_ids=("3",),
        created_ms=NOW - 1000,
        last_seen_ms=NOW - 500,
        consented_ms=None,
    )
    return SessionRecord(**{**base, **changes})


def sealed(**changes) -> dict:
    doc = seal(record(**changes), KEY)
    doc[EXPIRES_FIELD] = datetime.fromtimestamp((NOW + TTL) / 1000, UTC)
    return doc


def forged(doc: dict) -> dict:
    """Assinado "à força" (quem tem a chave e erra o formato): o MAC confere, o formato não."""
    return {**doc, "mac": _mac(KEY, canonical(doc))}


def verdict(doc, key=KEY):
    return check(doc, key, now_ms=NOW, ttl_ms=TTL, idle_ms=IDLE)


def test_documento_bom_volta_igual_e_nunca_traz_o_valor_cru():
    doc = sealed()

    got, reason = verdict(doc)

    assert reason == "" and got == record()
    assert "token-cru" not in str(doc)


def test_expires_at_truncado_em_ms_pelo_mongo_ainda_valida():
    doc = sealed()
    doc[EXPIRES_FIELD] = doc[EXPIRES_FIELD].replace(microsecond=123000)

    assert verdict(doc)[1] == ""


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("_id",), session_hash("outro")),
        (("kind",), KIND_COOKIE),
        (("key_fingerprint",), "e" * 64),
        (("user", "id"), "1002"),
        (("user", "username"), "mallory"),
        (("guilds", 0, "permissions"), "9"),
        (("guilds", 0, "owner"), False),
        (("member_guild_ids",), ["3", "4"]),
        (("created_ms",), NOW - 2000),
        (("last_seen_ms",), NOW),
        (("consented_ms",), NOW - 900),
        (("v",), 2),
    ],
)
def test_c4_qualquer_campo_alterado_derruba_o_mac(path, value):
    doc = sealed()
    node = doc
    for part in path[:-1]:
        node = node[part]
    node[path[-1]] = value

    assert verdict(doc) == (None, REASON_MAC)


@pytest.mark.parametrize("mac", [None, "", "0" * 64, "zz", 123])
def test_c4_mac_ausente_ou_errado(mac):
    doc = sealed()
    if mac is None:
        del doc["mac"]
    else:
        doc["mac"] = mac

    assert verdict(doc) == (None, REASON_MAC)


@pytest.mark.parametrize(
    "changes",
    [
        {"id_hash": "A" * 64},  # _id fora do formato (maiúsculas)
        {"id_hash": "a" * 63},
        {"kind": KIND_COOKIE},  # cookie com impressão de chave
        {"key_fingerprint": None},  # api sem impressão
        {"kind": "outro"},
        {"user": {"id": "1001", "username": "a", "global_name": None}},  # campo faltando
        {"user": {"id": 1001, "username": "a", "global_name": None, "avatar": None}},  # id como int
        {"guilds": ({"id": "1", "name": "x", "icon": None, "owner": 1, "permissions": "8"},)},  # bool como int
        {"created_ms": True},
        {"last_seen_ms": NOW - 5000},  # visto antes de criado
    ],
)
def test_formato_invalido_nao_e_assinado_e_assinado_a_forca_e_descartado(changes):
    with pytest.raises(RecordError):
        seal(record(**changes), KEY)

    assert verdict(forged(record(**changes).unsigned())) == (None, REASON_FORMAT)


def test_versao_diferente_assinada_e_descartada_pela_versao():
    assert verdict(forged({**record().unsigned(), "v": 2})) == (None, REASON_VERSION)


def test_c6_epoca_ou_segredo_trocado_descarta_tudo():
    doc = sealed()

    assert verdict(doc, session_key("s" * 64, 2)) == (None, REASON_MAC)
    assert verdict(doc, session_key("t" * 64, 1)) == (None, REASON_MAC)


def test_documento_grande_demais_nem_e_gravado_nem_lido():
    big_user = {"id": "1", "username": "x" * MAX_DOCUMENT_BYTES, "global_name": None, "avatar": None}
    with pytest.raises(RecordError):
        seal(record(user=big_user), KEY)

    assert verdict({**sealed(), "user": big_user}) == (None, REASON_SIZE)


def test_vencida_pelo_ttl_pela_ociosidade_ou_vinda_do_futuro():
    assert verdict(sealed(created_ms=NOW - TTL, last_seen_ms=NOW - 10))[1] == REASON_EXPIRED
    assert verdict(sealed(created_ms=NOW - IDLE - 10, last_seen_ms=NOW - IDLE - 1))[1] == REASON_EXPIRED
    future = NOW + FUTURE_SKEW_MS + 1
    assert verdict(sealed(created_ms=future, last_seen_ms=future))[1] == REASON_FUTURE
    assert verdict(sealed(created_ms=NOW + 1000, last_seen_ms=NOW + 1000))[1] == ""  # dentro dos 60 s


def test_carga_descarta_e_apaga_os_ruins_mantem_os_bons_e_respeita_revogacao_e_teto():
    good = [sealed(id_hash=session_hash(f"t{i}"), last_seen_ms=NOW - 100 * i) for i in range(4)]
    tampered = {**sealed(id_hash=session_hash("x")), "kind": KIND_COOKIE}
    junk = {"_id": 7}  # sem mac e sem _id legível: só conta

    result = select_for_load(
        [*good, tampered, junk, "lixo"],
        KEY,
        now_ms=NOW,
        ttl_ms=TTL,
        idle_ms=IDLE,
        limit=2,
        revoked_ids={good[0]["_id"]},
    )

    assert [r.id_hash for r in result.kept] == [good[2]["_id"], good[1]["_id"]]  # do mais antigo ao mais recente
    assert set(result.discard_ids) == {good[0]["_id"], good[3]["_id"], tampered["_id"]}
    assert result.counts == {REASON_REVOKED: 1, REASON_OVERFLOW: 1, REASON_MAC: 2, REASON_FORMAT: 1}


def test_carga_descarta_por_usuario_revogado():
    result = select_for_load([sealed()], KEY, now_ms=NOW, ttl_ms=TTL, idle_ms=IDLE, limit=10, revoked_users={"1001"})

    assert result.kept == () and result.counts == {REASON_REVOKED: 1}


@pytest.mark.parametrize("is_recent", [login_is_recent, consent_is_recent])
def test_c3_idade_negativa_nunca_e_recente(is_recent):
    assert is_recent(1000.0, 1000.0 + 60) is True
    assert is_recent(1000.0, 1000.0 - 1) is False  # o relógio voltou
