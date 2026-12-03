"""Dublês da persistência das sessões do painel (T-PZ-SESS): banco falso com a semântica do Mongo, relógio falso e subida do store.

O ``FakeSessionBackend`` imita o que o adaptador real promete: ``replace`` **sem upsert**, ``delete_many`` por ``user.id``, carga
ordenada por ``last_seen_ms`` desc com teto e ``expires_at`` truncado em milissegundos (como o Mongo devolve). Falhas e esperas
são injetáveis por operação.
"""

from __future__ import annotations

import asyncio
import copy
from typing import Any

from empiremuse.panel.session_persistence import SessionPersistence, session_key
from empiremuse.panel.sessions import ManagedGuild, PanelUser, SessionStore
from empiremuse.panel.settings import load_session_limits

SECRET = "segredo-persistente-de-teste-".ljust(64, "x")
FP = "a" * 64
OTHER_FP = "b" * 64
T0 = 1_764_633_600.0  # 2025-12-02T00:00:00Z
USER = PanelUser("1001", "alice", "Alice", "av1")
OTHER_USER = PanelUser("2002", "bob", None, None)
GUILDS = (ManagedGuild("1", "Servidor", None, 8, True), ManagedGuild("2", "Outro", "ic", 2**40, False))


class Clock:
    def __init__(self, start: float = T0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class BackendDown(Exception):
    """Falha injetada (o nome da classe é o que iria ao log)."""


class FakeSessionBackend:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.fail: set[str] = set()  # operações que levantam ``BackendDown``
        self.hold: dict[str, asyncio.Event] = {}  # operações que esperam o evento antes de rodar
        self.calls: list[str] = []
        self.load_hangs = False

    async def _enter(self, name: str) -> None:
        self.calls.append(name)
        gate = self.hold.get(name)
        if gate is not None:
            await gate.wait()
        if name in self.fail:
            raise BackendDown(name)

    async def ensure_indexes(self) -> None:
        await self._enter("indexes")

    async def insert(self, doc: dict[str, Any]) -> None:
        await self._enter("insert")
        if doc["_id"] in self.docs:
            raise BackendDown("duplicate")
        self.docs[doc["_id"]] = copy.deepcopy(doc)

    async def replace(self, doc: dict[str, Any]) -> None:
        await self._enter("replace")
        if doc["_id"] in self.docs:  # sem upsert
            self.docs[doc["_id"]] = copy.deepcopy(doc)

    async def delete_one(self, doc_id: str) -> None:
        await self._enter("delete_one")
        self.docs.pop(doc_id, None)

    async def delete_users(self, user_ids) -> None:
        await self._enter("delete_users")
        targets = set(user_ids)
        self.docs = {k: v for k, v in self.docs.items() if v.get("user", {}).get("id") not in targets}

    async def load(self, limit: int) -> list[Any]:
        await self._enter("load")
        if self.load_hangs:
            await asyncio.Event().wait()
        ordered = sorted(self.docs.values(), key=lambda d: d.get("last_seen_ms", 0), reverse=True)[:limit]
        out = []
        for doc in ordered:
            item = copy.deepcopy(doc)
            if "expires_at" in item:  # o Mongo guarda datas em ms
                stamp = item["expires_at"]
                item["expires_at"] = stamp.replace(microsecond=stamp.microsecond // 1000 * 1000)
            out.append(item)
        return out

    async def purge(self) -> None:
        await self._enter("purge")
        self.docs.clear()


async def no_wait(_seconds: float) -> None:
    await asyncio.sleep(0)


async def never(_seconds: float) -> None:
    await asyncio.Event().wait()


def make_store(
    backend: FakeSessionBackend,
    clock: Clock,
    *,
    secret: str = SECRET,
    epoch: int = 1,
    ttl_hours: int = 12,
    idle_minutes: int = 60,
    load_timeout_s: float = 5.0,
    is_blocked=None,
    wait_for=asyncio.wait_for,
) -> SessionStore:
    limits = load_session_limits({"PANEL_SESSION_TTL_HOURS": ttl_hours, "PANEL_SESSION_IDLE_MINUTES": idle_minutes})
    store = SessionStore(limits, clock=clock)
    persistence = SessionPersistence(
        backend,
        session_key(secret, epoch),
        source="TESTE",
        load_timeout_s=load_timeout_s,
        sleep=no_wait,
        wait_for=wait_for,
    )
    store.attach(persistence, is_blocked=is_blocked)
    return store


async def boot(backend: FakeSessionBackend, clock: Clock, **kwargs: Any) -> SessionStore:
    """Uma subida: liga a persistência e carrega (o lote de ``last_seen`` só roda quando o teste chama)."""
    store = make_store(backend, clock, **kwargs)
    await store.start(sleep=never)
    return store


async def settle(store: SessionStore) -> None:
    """Deixa o gravador esvaziar a fila (sem relógio real: só voltas do laço)."""
    writer = store._persistence.writer
    for _ in range(200):
        if writer.pending == 0:
            return
        await asyncio.sleep(0)
    raise AssertionError("o gravador não esvaziou a fila")


async def restart(old: SessionStore, backend: FakeSessionBackend, clock: Clock, **kwargs: Any) -> SessionStore:
    await settle(old)
    await old.close()
    return await boot(backend, clock, **kwargs)
