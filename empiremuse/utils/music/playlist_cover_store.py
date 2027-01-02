"""Persistência do ícone da playlist pela capa (PI-60): coleções próprias do banco global, nunca o documento das playlists.

- ``playlist_covers``: um documento por (servidor, escopo, nome ``casefold``), com ``url_hash``, ``cover_key`` e os instantes. Fica fora
  da exportação e da importação, e gravá-lo não sobe o ``rev`` do documento único do servidor (o formulário do painel não dá conflito).
- ``cover_refs``: por ``cover_key``, os servidores que a usam, o primeiro servidor e a data. Registro de origem para incidente: só no
  banco, nunca no log. Sem uso, fica como lápide (``guilds`` vazio, primeiro servidor e data mantidos) até o emoji sair das listagens.
- ``cover_blocklist``: chaves bloqueadas pelo dono (durável e global; motivo em código fixo).
- ``cover_guilds``: a lista do dono (``allowed``) e o bloqueio por servidor (``blocked``).
- ``cover_usage``: por ``application_id``, o ``last_used`` de cada ``plc_*`` (para o despejo LRU).

Toda leitura levanta no erro do banco (quem varre decide: erro = zero deletes). Apagar é ``delete_many`` por id, que apaga de verdade
no MongoDB e no ``LocalDatabase`` (o ``delete_matching`` do ``LocalDatabase`` não apaga nada e não é usado aqui).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple, Optional

from empiremuse.rules.guild_retention import guild_key
from empiremuse.rules.playlist_cover import (
    CoverState,
    is_cover_key,
    is_plc_name,
    state_from_doc,
    state_guild,
    state_to_doc,
)

COVERS_DB = "global"
STATES = "playlist_covers"
REFS = "cover_refs"
BLOCKLIST = "cover_blocklist"
GUILDS = "cover_guilds"
USAGE = "cover_usage"

ALLOWED, BLOCKED = "allowed", "blocked"
GUILD_STATUSES = frozenset({ALLOWED, BLOCKED})
BLOCK_REASONS = frozenset({"abuse", "nsfw", "illegal", "copyright", "other"})


class RefRecord(NamedTuple):
    guilds: frozenset[int]
    first_guild: int  # 0: os dados do servidor foram apagados
    first_at: float
    changed_at: float


def _gid(value: object) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def _gids(value: object) -> frozenset[int]:
    items = value if isinstance(value, list) else []
    return frozenset(g for g in (_gid(item) for item in items) if g is not None)


def _time(value: object) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else 0.0


def ref_from_doc(doc: Mapping[str, Any]) -> Optional[RefRecord]:
    guilds, first = doc.get("guilds"), doc.get("first_guild")
    first = 0 if first == 0 and not isinstance(first, bool) else _gid(first)
    if not isinstance(guilds, list) or first is None:
        return None
    return RefRecord(_gids(guilds), first, _time(doc.get("first_at")), _time(doc.get("changed_at")))


def ref_to_doc(record: RefRecord) -> dict:
    return {
        "guilds": sorted(record.guilds),
        "first_guild": record.first_guild,
        "first_at": record.first_at,
        "changed_at": record.changed_at,
    }


class CoverStore:
    def __init__(self, database: Any) -> None:
        self._db = database

    async def _all(self, db_name: str) -> list[dict]:
        """Todos os documentos da coleção; o erro do banco sobe (nunca vira lista vazia)."""
        documents = await self._db.query_data(db_name=db_name, collection=COVERS_DB)
        return [dict(document) for document in documents]

    async def _save(self, id_: object, doc: dict, db_name: str) -> None:
        # sem o cache de documentos: estas coleções nunca são lidas pelo ``get_data`` e expulsariam documentos de servidor quentes
        await self._db.update_data(str(id_), dict(doc), db_name=db_name, collection=COVERS_DB, cached=False)

    async def _delete(self, ids: Iterable[object], db_name: str) -> int:
        unique = [str(i) for i in dict.fromkeys(ids)]
        if not unique:
            return 0
        return int(await self._db.delete_many(unique, db_name=db_name, collection=COVERS_DB))

    # ------------------------------------------------------------------ estado por playlist

    async def states(self) -> tuple[dict[str, CoverState], int]:
        """``({_id: estado}, documentos ilegíveis)``."""
        found: dict[str, CoverState] = {}
        bad = 0
        for doc in await self._all(STATES):
            state = state_from_doc(doc)
            if state is None or not isinstance(doc.get("_id"), str):
                bad += 1
            else:
                found[doc["_id"]] = state
        return found, bad

    async def save_state(self, state_id: str, state: CoverState) -> None:
        await self._save(state_id, state_to_doc(state), STATES)

    async def delete_states(self, ids: Iterable[str]) -> int:
        return await self._delete(ids, STATES)

    # ------------------------------------------------------------------ origem (IC4d)

    async def refs(self) -> dict[str, RefRecord]:
        found: dict[str, RefRecord] = {}
        for doc in await self._all(REFS):
            key = doc.get("_id")
            record = ref_from_doc(doc)
            if is_cover_key(key) and record is not None:
                found[key] = record  # type: ignore[index]
        return found

    async def ref(self, key: str) -> Optional[RefRecord]:
        doc = await self._db.find_doc(key, db_name=REFS, collection=COVERS_DB)
        return ref_from_doc(doc) if doc else None

    async def save_ref(self, key: str, record: RefRecord) -> None:
        await self._save(key, ref_to_doc(record), REFS)

    async def delete_refs(self, keys: Iterable[str]) -> int:
        return await self._delete(keys, REFS)

    # ------------------------------------------------------------------ bloqueio de capa (IC4b)

    async def blocklist(self) -> dict[str, dict]:
        return {doc["_id"]: doc for doc in await self._all(BLOCKLIST) if is_cover_key(doc.get("_id"))}

    async def block(self, key: str, reason: str, guilds: Iterable[int], now: float) -> None:
        doc = {"reason": reason if reason in BLOCK_REASONS else "other", "blocked_at": now, "guilds": sorted(guilds)}
        await self._save(key, doc, BLOCKLIST)

    async def is_blocked(self, key: str) -> bool:
        """A chave está na lista durável (leitura pontual; o erro do banco sobe e quem cria recusa)."""
        return bool(await self._db.find_doc(key, db_name=BLOCKLIST, collection=COVERS_DB))

    async def unblock(self, key: str) -> int:
        return await self._delete([key], BLOCKLIST)

    # ------------------------------------------------------------------ lista do dono e bloqueio de servidor (IC4c, D3)

    async def guilds(self) -> dict[int, str]:
        found: dict[int, str] = {}
        for doc in await self._all(GUILDS):
            gid, status = _gid(doc.get("_id")), doc.get("status")
            if gid is not None and status in GUILD_STATUSES:
                found[gid] = status  # type: ignore[assignment]
        return found

    async def set_guild(self, guild_id: int, status: str, now: float) -> None:
        if status not in GUILD_STATUSES:
            raise ValueError("estado de servidor desconhecido")
        await self._save(int(guild_id), {"status": status, "changed_at": now}, GUILDS)

    async def remove_guild(self, guild_id: int) -> int:
        return await self._delete([int(guild_id)], GUILDS)

    # ------------------------------------------------------------------ dados de um servidor sem bots

    async def traces(self) -> list[tuple[int, str]]:
        """``(servidor, documento)`` de tudo o que ``forget_guild`` tira: o bloqueio do servidor e o primeiro servidor de uma capa bloqueada
        são registros de moderação e não entram."""
        blocked = await self.blocklist()
        found = [(gid, doc["_id"]) for doc in await self._all(STATES) if (gid := state_guild(doc.get("_id")))]
        for doc in await self._all(GUILDS):
            if (gid := guild_key(doc.get("_id"))) and doc.get("status") != BLOCKED:
                found.append((gid, str(gid)))
        for key, record in (await self.refs()).items():
            first = frozenset() if key in blocked else frozenset({record.first_guild}) - {0}
            found += [(gid, key) for gid in record.guilds | first]
        found += [(gid, key) for key, doc in blocked.items() for gid in _gids(doc.get("guilds"))]
        return found

    async def forget_guild(self, guild_id: int, now: float) -> None:
        """Tira o servidor de todas as coleções daqui, menos os dois registros de ``traces``. Sair de ``guilds`` é uma mudança de uso: o prazo da
        origem conta de ``now``."""
        blocked = await self.blocklist()
        await self.delete_states(
            [doc["_id"] for doc in await self._all(STATES) if state_guild(doc.get("_id")) == guild_id]
        )
        for key, record in (await self.refs()).items():
            erased = record.first_guild == guild_id and key not in blocked
            new = record._replace(
                guilds=record.guilds - {guild_id},
                first_guild=0 if erased else record.first_guild,
                changed_at=now if guild_id in record.guilds else record.changed_at,
            )
            if new != record:
                await self.save_ref(key, new)
        for key, doc in blocked.items():
            if guild_id in (guilds := _gids(doc.get("guilds"))):
                await self._save(key, {"guilds": sorted(guilds - {guild_id})}, BLOCKLIST)
        if (await self.guilds()).get(guild_id) != BLOCKED:
            await self.remove_guild(guild_id)

    # ------------------------------------------------------------------ uso por aplicação

    async def usage(self, application_id: int) -> dict[str, int]:
        doc = await self._db.find_doc(str(application_id), db_name=USAGE, collection=COVERS_DB)
        used = (doc or {}).get("last_used")
        if not isinstance(used, dict):
            return {}
        return {
            name: int(ms)
            for name, ms in used.items()
            if is_plc_name(name) and isinstance(ms, int) and not isinstance(ms, bool)
        }

    async def save_usage(self, application_id: int, last_used: Mapping[str, int]) -> None:
        await self._save(int(application_id), {"last_used": dict(last_used)}, USAGE)
