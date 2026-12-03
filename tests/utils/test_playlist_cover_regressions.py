"""Regressões da rodada 1 da revisão do ícone da playlist pela capa (Alto), uma por defeito real:

- o bloqueio do dono (capa ou servidor) feito no meio da varredura do coletor nunca é desfeito pela fotografia dela, e a criação recusa a
  chave bloqueada (memória ou lista durável) e a que não está em uso;
- a busca que falha com erro do ``aiohttp`` ou do banco respeita a janela de 1 h;
- o coletor não apaga nada com um bot do pool fora do ar, e apaga o emoji de um servidor de onde o bot saiu;
- o laço de criação sobrevive a erro que não é ``HTTPException`` e não registra traceback;
- ``400``/50035 sem o nome na listagem conta tentativa (sem laço de POST mais GET);
- o painel da Jukebox é redesenhado quando a capa mostrada muda;
- a varredura lê só os servidores com estado de capa, e a origem vira lápide enquanto o emoji pode existir.

Mesmos dublês de ``test_playlist_cover_service``; relógio injetado, sem ``sleep`` real.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from empiremuse.rules.playlist_cover import GC_GRACE_S, REF_TOMBSTONE_S, UPLOAD_TRIES_PER_DAY, plc_name, state_id
from empiremuse.utils.db import DBModel
from empiremuse.utils.music.playlist_cover_emojis import registry
from empiremuse.utils.music.playlist_cover_service import playlist_emoji
from empiremuse.utils.music.playlist_cover_store import BLOCKED, CoverStore, RefRecord
from tests.support.emojis_app import erro_http
from tests.utils.test_playlist_cover_service import (  # noqa: F401 - clean_registry é fixture autouse
    BLOCKED_KEY,
    GID,
    LIVE,
    NOW,
    ORPHAN,
    PLAYLIST,
    Clock,
    FakeBot,
    FakeSource,
    allow,
    app_with,
    clean_registry,
    listed,
    live_none,
    make_service,
    png,
    with_live_state,
)

pytestmark = [pytest.mark.critical, pytest.mark.regression]


class PausingStore(CoverStore):
    """Store que para na última leitura da varredura (``cover_refs``) até o teste soltar: a intercalação da revisão."""

    def __init__(self, database):
        super().__init__(database)
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def refs(self):
        self.reached.set()
        await self.release.wait()
        return await super().refs()


async def scan_paused_while(service, db, action):
    """Roda ``action`` enquanto a varredura está parada na leitura das referências e devolve o resultado dela."""
    store = PausingStore(db)
    service.store = store
    scan = asyncio.create_task(service.collect())
    await store.reached.wait()
    owner = asyncio.create_task(action())
    for _ in range(10):
        await asyncio.sleep(0)
    store.release.set()
    await scan
    return await owner


def with_refresh(service) -> MagicMock:
    refresh = MagicMock()
    service.pool.servers.playlists.refresh_idle = refresh
    return refresh


def refreshed(refresh: MagicMock) -> set[int]:
    return {call.args[0] for call in refresh.call_args_list}


# ---------------------------------------------------------------------- M1: a varredura não desfaz o dono


@pytest.mark.asyncio
async def test_a_cover_blocked_during_the_scan_stays_blocked_and_is_never_created(tmp_path):
    bot = FakeBot()
    service, db = await make_service(tmp_path, bots=[bot])
    await with_live_state(service, key=BLOCKED_KEY)

    await scan_paused_while(service, db, lambda: service.block_key(BLOCKED_KEY, "abuse"))
    code = await registry()[9].create(GID, BLOCKED_KEY, png, service.live_keys, service.creation_refused)

    assert service.is_blocked(BLOCKED_KEY)
    assert all(s.cover_key != BLOCKED_KEY for s in service.states.values())
    assert code == "blocked" and bot.created == []


@pytest.mark.asyncio
async def test_a_server_blocked_during_the_scan_stays_blocked(tmp_path):
    service, db = await make_service(tmp_path, bots=[FakeBot()])
    await with_live_state(service)

    await scan_paused_while(service, db, lambda: service.set_guild(GID, BLOCKED))

    assert not service.guild_enabled(GID)
    assert LIVE not in service.live_keys()


@pytest.mark.asyncio
async def test_creation_refuses_a_key_blocked_only_in_the_durable_list_or_not_in_use(tmp_path):
    bot = FakeBot()
    service, _db = await make_service(tmp_path, bots=[bot])
    await with_live_state(service)
    app = registry()[9]

    assert await app.create(GID, ORPHAN, png, service.live_keys, service.creation_refused) == "unused"
    await service.store.block(LIVE, "abuse", [GID], NOW)  # outro processo bloqueou; a memória ainda não sabe
    assert await app.create(GID, LIVE, png, service.live_keys, service.creation_refused) == "blocked"
    assert bot.created == []


# ---------------------------------------------------------------------- busca que falha: a janela de 1 h vale


class DisconnectingSource(FakeSource):
    async def pixels(self, source):
        self.calls += 1
        raise aiohttp.ServerDisconnectedError()


@pytest.mark.asyncio
async def test_a_dropped_connection_is_a_network_failure_and_waits_the_hour(tmp_path):
    bot = FakeBot()
    service, _db = await make_service(tmp_path, bots=[bot])
    service.source = DisconnectingSource()
    await service.load()

    assert await service.build(PLAYLIST.url) == (None, "network")
    assert await service.fetch(GID, "jukebox", PLAYLIST.name, PLAYLIST.url) is None
    assert service.cover_emoji(bot, GID, PLAYLIST) is None

    assert service._fetching == set()  # o render dentro da hora não agendou outra busca


@pytest.mark.asyncio
async def test_a_fetch_whose_state_cannot_be_saved_still_waits_the_hour(tmp_path):
    bot = FakeBot()
    clock = Clock()
    service, _db = await make_service(tmp_path, bots=[bot], clock=clock)
    service.source = FakeSource()
    await service.load()
    service.store.save_state = AsyncMock(side_effect=TimeoutError("banco fora"))

    service.cover_emoji(bot, GID, PLAYLIST)
    for _ in range(20):
        await asyncio.sleep(0)
        if not service._fetching:
            break
    service.cover_emoji(bot, GID, PLAYLIST)
    within_hour = set(service._fetching)
    clock.now += 3600
    service.cover_emoji(bot, GID, PLAYLIST)

    assert within_hour == set() and service._fetching == {state_id(GID, "jukebox", PLAYLIST.name)}
    await service.close()


# ---------------------------------------------------------------------- coletor: bot fora do ar e bot que saiu


@pytest.mark.asyncio
async def test_a_bot_that_is_not_ready_means_zero_deletes(tmp_path):
    bot = FakeBot(emojis=[listed(plc_name(ORPHAN))])
    service, _db = await make_service(tmp_path, bots=[bot])
    await with_live_state(service)
    service._unreferenced_since[ORPHAN] = NOW - 2 * GC_GRACE_S
    bot.ready = False

    assert await service.collect() == 0 and bot.deleted == []


@pytest.mark.asyncio
async def test_the_emoji_of_a_server_the_bot_left_is_collected(tmp_path):
    bot = FakeBot(emojis=[listed(plc_name(LIVE))])
    clock = Clock()
    service, _db = await make_service(tmp_path, bots=[bot], clock=clock)
    await with_live_state(service)
    bot.guilds = set()

    assert LIVE not in service.live_keys()
    assert await service.collect() == 0  # começa a carência
    clock.now += GC_GRACE_S
    assert await service.collect() == 1 and bot.emojis == []


# ---------------------------------------------------------------------- fila de criação


@pytest.mark.asyncio
async def test_an_unexpected_error_never_kills_the_creation_loop_nor_logs_a_traceback(tmp_path, caplog):
    bot = FakeBot()
    service, _db = await make_service(tmp_path, bots=[bot])
    await service.load()
    await service.register_bot(bot)
    app = registry()[9]
    app.create = AsyncMock(side_effect=[RuntimeError("defeito"), "created"])

    with caplog.at_level(logging.INFO):
        app.enqueue(GID, LIVE)
        app.enqueue(GID, ORPHAN)
        for _ in range(20):
            await asyncio.sleep(0)

    assert app.create.await_count == 2
    assert all(record.exc_info is None for record in caplog.records)
    assert "defeito" not in caplog.text
    await service.close()


@pytest.mark.asyncio
async def test_a_400_that_is_not_a_taken_name_counts_a_try_and_stops_the_loop():
    bot = FakeBot()
    bot.fetch_application_emojis = AsyncMock(return_value=[])
    app = app_with(bot)

    for _ in range(UPLOAD_TRIES_PER_DAY):
        bot.create_error = erro_http(400, codigo=50035)
        assert await app.create(GID, LIVE, png, live_none, allow) == "upload"
        app.next_item()

    assert app.enqueue(GID, LIVE) == "tries"
    assert bot.fetch_application_emojis.await_count == UPLOAD_TRIES_PER_DAY


@pytest.mark.asyncio
async def test_a_429_sleeps_without_holding_the_app_lock():
    bot = FakeBot()
    app = app_with(bot)
    held: list[bool] = []
    app._sleep = AsyncMock(side_effect=lambda _s: held.append(app.lock.locked()))
    bot.create_error = erro_http(429, retry_after=7.0)

    assert await app.create(GID, LIVE, png, live_none, allow) == "rate_limited"
    assert held == [False]


# ---------------------------------------------------------------------- mensagens persistentes (C6, C13)


@pytest.mark.asyncio
async def test_the_jukebox_panel_is_redrawn_when_the_shown_cover_changes(tmp_path):
    bot = FakeBot()
    service, _db = await make_service(tmp_path, bots=[bot])
    service.source = FakeSource()
    await service.load()
    refresh = with_refresh(service)

    key = await service.fetch(GID, "jukebox", PLAYLIST.name, PLAYLIST.url)  # chave nova
    assert refreshed(refresh) == {GID}
    refresh.reset_mock()
    app = registry()[9]
    await service._create_one(app, *app.next_item())  # emoji criado
    assert bot.created == [plc_name(key)] and refreshed(refresh) == {GID}
    refresh.reset_mock()
    await service.block_key(key, "abuse")
    assert refreshed(refresh) == {GID}
    refresh.reset_mock()
    await service.set_guild(GID, None)
    assert refreshed(refresh) == {GID}


@pytest.mark.asyncio
async def test_a_server_blocked_by_another_process_is_redrawn_by_the_next_scan(tmp_path):
    service, _db = await make_service(tmp_path, bots=[FakeBot()])
    await with_live_state(service)
    refresh = with_refresh(service)
    await service.store.set_guild(GID, BLOCKED, NOW)

    await service.collect()

    assert refreshed(refresh) == {GID}


@pytest.mark.asyncio
async def test_an_evicted_emoji_is_reported_as_changed():
    bot = FakeBot()
    app = app_with(bot)
    app.reindex([])
    old = listed(plc_name(ORPHAN))
    app.reindex([SimpleNamespace(name=old.name, emoji_id=old.id)])
    app.take_changed()

    app.drop([plc_name(ORPHAN)])

    assert app.take_changed() == {ORPHAN} and app.take_changed() == frozenset()


# ---------------------------------------------------------------------- varredura e origem


@pytest.mark.asyncio
async def test_the_scan_reads_only_the_servers_with_cover_state_and_only_their_playlists(tmp_path):
    service, db = await make_service(tmp_path, bots=[FakeBot()])
    calls: list[dict] = []
    original = db.query_data

    async def spy(db_name, collection, filter=None, limit=None, projection=None):
        if db_name == DBModel.servers:
            calls.append({"filter": filter, "projection": projection})
        return await original(db_name, collection, filter, limit, projection)

    db.query_data = spy
    await service.load()
    await service.collect()
    assert calls == []  # sem estado de capa, nenhum servidor lido

    await with_live_state(service)
    await service.collect()
    assert calls == [{"filter": {"_id": {"$in": [str(GID)]}}, "projection": {"playlists": 1}}]


@pytest.mark.asyncio
async def test_the_origin_stays_as_a_tombstone_while_the_emoji_may_still_exist(tmp_path):
    bot = FakeBot(emojis=[listed(plc_name(LIVE))])
    clock = Clock()
    service, _db = await make_service(tmp_path, bots=[bot], clock=clock)
    await with_live_state(service)
    await service.store.save_ref(LIVE, RefRecord(frozenset({GID}), GID, NOW - 60, NOW - 60))

    await service.set_guild(GID, BLOCKED)
    await service.collect()
    tombstone = await service.origin(LIVE)
    clock.now += GC_GRACE_S
    await service.collect()  # o emoji sai
    still = await service.origin(LIVE)
    clock.now += REF_TOMBSTONE_S
    await service.collect()

    assert tombstone == RefRecord(frozenset(), GID, NOW - 60, NOW)
    assert bot.emojis == [] and still == tombstone
    assert await service.origin(LIVE) is None


# ---------------------------------------------------------------------- sugestões triviais


@pytest.mark.asyncio
async def test_purge_mode_stops_listing_an_app_after_a_clean_listing(tmp_path):
    bot = FakeBot(emojis=[listed(plc_name(LIVE))])
    service, _db = await make_service(tmp_path, bots=[bot], enabled=False)
    lists = []
    bot.on_list = lambda: lists.append(1)

    for _ in range(4):
        await service.collect()

    assert bot.emojis == [] and len(lists) == 2


@pytest.mark.asyncio
async def test_a_resolver_defect_falls_back_to_the_icon(tmp_path):
    bot = FakeBot()
    service, _db = await make_service(tmp_path, bots=[bot])
    bot.pool = SimpleNamespace(playlist_covers=service)
    service.resolve = MagicMock(side_effect=RuntimeError("defeito"))

    assert playlist_emoji(bot, GID, PLAYLIST._replace(icon="🎸"), "▶️") == "🎸"
