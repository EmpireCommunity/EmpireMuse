"""Ícone da playlist pela capa (Alto): o coletor nunca apaga sem varredura completa nem fora do padrão ``plc_*`` (IC6), a fila é justa e
respeita cota, orçamento e o ``429`` (IC5), a chave bloqueada não volta por outro servidor (IC4b), o resolvedor só mostra capa em
servidor liberado (D3), e os deletes do store apagam de verdade no ``LocalDatabase`` e no MongoDB.

Dublês de bot, app e banco; ``LocalDatabase`` real em ``tmp_path``. Relógio injetado, sem ``sleep``.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cachetools import TTLCache

from empiremuse.rules.playlist_cover import (
    GC_GRACE_S,
    GC_MAX_DELETES,
    GUILD_DAILY_BUDGET,
    PLC_CAP,
    REF_TOMBSTONE_S,
    CoverState,
    IndexEntry,
    name_hash,
    plc_name,
    state_id,
    url_hash,
)
from empiremuse.rules.playlists import Playlist, to_doc
from empiremuse.utils.db import DBModel, LocalDatabase, MongoDatabase
from empiremuse.utils.music import playlist_cover_emojis as emojis_module
from empiremuse.utils.music.playlist_cover_emojis import AppCoverEmojis, registry
from empiremuse.utils.music.playlist_cover_service import PlaylistCoverService, playlist_emoji
from empiremuse.utils.music.playlist_cover_store import ALLOWED, COVERS_DB, STATES, CoverStore, RefRecord
from tests.support.emojis_app import erro_http

pytestmark = pytest.mark.critical

NOW = 1_800_000_000.0
GID, OTHER = 111, 222
LIVE, ORPHAN, BLOCKED_KEY = "a" * 20, "b" * 20, "c" * 20
URL = "https://www.youtube.com/playlist?list=PLabcdef"
PLAYLIST = Playlist(1, "Rock", "", (), URL)


def emoji_id_at(seconds: float) -> int:
    return (int(seconds * 1000) - 1420070400000) << 22


class Clock:
    def __init__(self, now: float = NOW):
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeBot:
    """Um bot do pool: listagem de emojis do app, criação, delete por id e os servidores em que está."""

    def __init__(self, app_id: int = 9, guilds=(GID,), emojis=()):
        self.application_id = app_id
        self.guilds = set(guilds)
        self.emojis = list(emojis)
        self.list_error: Exception | None = None
        self.on_list = None
        self.deleted: list[int] = []
        self.created: list[str] = []
        self.create_error: Exception | None = None
        self.ready = True
        self.http = SimpleNamespace(delete_app_emoji=AsyncMock(side_effect=self._delete))

    def is_ready(self):
        return self.ready

    def is_closed(self):
        return False

    def get_guild(self, gid):
        return SimpleNamespace(id=gid, name=f"S{gid}") if gid in self.guilds else None

    async def fetch_application_emojis(self):
        if self.on_list is not None:
            self.on_list()
        if self.list_error is not None:
            raise self.list_error
        return list(self.emojis)

    async def _delete(self, app_id, emoji_id):
        self.deleted.append(emoji_id)
        self.emojis = [e for e in self.emojis if e.id != emoji_id]

    async def create_application_emoji(self, *, name, image):
        if self.create_error is not None:
            error, self.create_error = self.create_error, None
            raise error
        item = SimpleNamespace(name=name, id=emoji_id_at(NOW), animated=False)
        self.emojis.append(item)
        self.created.append(name)
        return item


_SEQ = iter(range(1, 1_000_000))


def listed(name: str, age_s: float = 7200) -> SimpleNamespace:
    """Um emoji da listagem com id único (o snowflake carrega a idade; os bits baixos, a sequência)."""
    return SimpleNamespace(name=name, id=emoji_id_at(NOW - age_s) + next(_SEQ), animated=False)


class FailingDB(LocalDatabase):
    """``LocalDatabase`` que falha a leitura de uma coleção (banco instável no meio da varredura)."""

    fail_on: str | None = None

    async def query_data(self, db_name, collection, filter=None, limit=None, projection=None):
        if db_name == self.fail_on:
            raise TimeoutError("banco fora")
        return await super().query_data(db_name, collection, filter, limit, projection)


@pytest.fixture(autouse=True)
def clean_registry():
    registry().clear()
    yield
    registry().clear()


async def make_service(tmp_path, *, bots, enabled=True, playlists=(PLAYLIST,), clock=None):
    db = FailingDB(str(tmp_path / "db"))
    doc = {"playlists": [to_doc(p) for p in playlists], "rev": 1}
    await db.update_data(str(GID), doc, db_name=DBModel.servers, collection="global")
    pool = SimpleNamespace(
        config={"PLAYLIST_COVER_EMOJI": enabled, "PLAYLIST_COVER_OVER_ICON": True},
        database=db,
        get_all_bots=lambda: bots,
        servers=SimpleNamespace(playlists=SimpleNamespace(list=AsyncMock(return_value=tuple(playlists)))),
    )
    service = PlaylistCoverService(pool, clock=clock or Clock())
    await service.store.set_guild(GID, ALLOWED, NOW)
    for bot in bots:
        app = emojis_module.ensure_app(bot)
        app._clock = service._clock
        async with app.lock:
            await app.refresh()
    return service, db


async def with_live_state(service, key=LIVE, playlist=PLAYLIST):
    state = CoverState(GID, "jukebox", name_hash(playlist.name), url_hash(playlist.url), key, NOW, NOW)
    await service.store.save_state(state_id(GID, "jukebox", playlist.name), state)
    await service.load()


# ---------------------------------------------------------------------- coletor (IC6)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failing", ["playlist_covers", DBModel.servers, "cover_guilds", "cover_blocklist", "cover_refs"]
)
async def test_a_failing_or_partial_database_read_means_zero_deletes(tmp_path, failing):
    bot = FakeBot(emojis=[listed(plc_name(ORPHAN))])
    clock = Clock()
    service, db = await make_service(tmp_path, bots=[bot], clock=clock)
    await with_live_state(service)  # com estado, a varredura lê os 5 (servidores só os que têm estado)
    service._unreferenced_since[ORPHAN] = NOW - 2 * GC_GRACE_S  # sem a falha, seria apagado agora
    db.fail_on = failing

    assert await service.collect() == 0
    assert bot.deleted == []


@pytest.mark.asyncio
async def test_only_exact_plc_orphans_go_after_the_grace_and_statics_stay(tmp_path):
    names = ["play", "plc_X", "plc_" + "B" * 20, plc_name(LIVE), plc_name(ORPHAN)]
    bot = FakeBot(emojis=[listed(n) for n in names])
    clock = Clock()
    service, _db = await make_service(tmp_path, bots=[bot], clock=clock)
    await with_live_state(service)

    assert await service.collect() == 0  # primeiro ciclo: começa a carência de 10 min
    clock.now += GC_GRACE_S
    assert await service.collect() == 1

    assert [e.name for e in bot.emojis] == names[:4]


@pytest.mark.asyncio
async def test_a_reference_created_between_the_scan_and_the_delete_is_kept(tmp_path):
    bot = FakeBot(emojis=[listed(plc_name(ORPHAN))])
    service, _db = await make_service(tmp_path, bots=[bot])
    await service.load()
    service._unreferenced_since[ORPHAN] = NOW - 2 * GC_GRACE_S
    late = CoverState(GID, "jukebox", "n", "u", ORPHAN, NOW, NOW)
    bot.on_list = lambda: service.states.__setitem__("tarde", late)  # gravada depois da varredura, antes do delete

    assert await service.collect() == 0
    assert bot.deleted == []


@pytest.mark.asyncio
async def test_a_deleted_playlist_leaves_an_orphan_state_that_is_really_deleted(tmp_path):
    bot = FakeBot()
    service, db = await make_service(tmp_path, bots=[bot], playlists=())
    await with_live_state(service)

    await service.collect()

    assert [d async for d in db.iter_data(db_name=STATES, collection=COVERS_DB)] == []
    assert service.live_keys() == frozenset()


@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_origin_of_a_cover_outlives_the_last_server_that_was_forgotten(tmp_path):
    """Tirar o servidor é o fim do uso: o prazo da origem, que é de outro servidor, começa aí e não na última mudança antiga."""
    service, _db = await make_service(tmp_path, bots=[FakeBot()])
    await service.store.save_ref(LIVE, RefRecord(frozenset({GID}), OTHER, 1.0, 1.0))
    await service.load()
    await service.forget_guild(GID)

    await service.collect()
    assert await service.origin(LIVE) == RefRecord(frozenset(), OTHER, 1.0, NOW)
    service._clock.now += REF_TOMBSTONE_S
    await service.collect()
    assert await service.origin(LIVE) is None


@pytest.mark.asyncio
async def test_purge_mode_deletes_every_plc_50_per_cycle_and_never_a_static(tmp_path):
    many = [listed(plc_name(f"{i:020x}"), age_s=60) for i in range(GC_MAX_DELETES + 5)]
    bot = FakeBot(emojis=[listed("play"), *many])
    service, _db = await make_service(tmp_path, bots=[bot], enabled=False)

    assert await service.collect() == GC_MAX_DELETES
    assert await service.collect() == 5
    assert [e.name for e in bot.emojis] == ["play"]


@pytest.mark.asyncio
async def test_without_a_fresh_listing_nothing_is_deleted(tmp_path):
    bot = FakeBot(emojis=[listed(plc_name(ORPHAN))])
    service, _db = await make_service(tmp_path, bots=[bot])
    await service.load()
    service._unreferenced_since[ORPHAN] = 0.0
    bot.list_error = erro_http(500)

    assert await service.collect() == 0 and bot.deleted == []


# ---------------------------------------------------------------------- bloqueio e resolvedor (IC4, D1, D3)


@pytest.mark.asyncio
async def test_a_blocked_key_never_comes_back_through_another_server(tmp_path, monkeypatch):
    bot = FakeBot(guilds=(GID, OTHER), emojis=[listed(plc_name(BLOCKED_KEY))])
    service, _db = await make_service(tmp_path, bots=[bot])
    await service.store.set_guild(OTHER, ALLOWED, NOW)
    await with_live_state(service, key=BLOCKED_KEY)
    await service.store.save_ref(BLOCKED_KEY, RefRecord(frozenset({GID}), GID, NOW, NOW))

    deleted, failed = await service.block_key(BLOCKED_KEY, "abuse")
    monkeypatch.setattr(service, "build", AsyncMock(return_value=(BLOCKED_KEY, "ok")))
    key = await service.fetch(OTHER, "jukebox", "Outra", URL)

    assert (deleted, failed, key) == (1, 0, None)
    assert bot.emojis == [] and registry()[9].pending() == 0
    assert service.states[state_id(GID, "jukebox", "Rock")].cover_key is None
    assert (await service.store.blocklist())[BLOCKED_KEY]["guilds"] == [GID]


@pytest.mark.asyncio
async def test_the_resolver_shows_the_cover_only_in_an_allowed_server_of_this_app(tmp_path):
    bot = FakeBot(guilds=(GID, OTHER), emojis=[listed(plc_name(LIVE))])
    service, _db = await make_service(tmp_path, bots=[bot])
    await with_live_state(service)
    bot.pool = SimpleNamespace(playlist_covers=service)
    with_icon = PLAYLIST._replace(icon="🎸")
    entry = registry()[9].index[plc_name(LIVE)]

    assert playlist_emoji(bot, GID, with_icon, "▶️") == f"<:{plc_name(LIVE)}:{entry.emoji_id}>"
    assert playlist_emoji(bot, OTHER, with_icon, "▶️") == "🎸"  # fora da lista do dono (C11)
    assert playlist_emoji(FakeBot(app_id=10), GID, with_icon, "▶️") == "🎸"  # outro app sem o emoji
    service.cover_over_icon = False
    assert playlist_emoji(bot, GID, with_icon, "▶️") == "🎸"  # D1 desligada
    service.enabled = False
    service.cover_over_icon = True
    assert playlist_emoji(bot, GID, PLAYLIST, "▶️") == "▶️"


# ---------------------------------------------------------------------- fila, cota e respostas (IC5)


def app_with(bot=None, clock=None) -> AppCoverEmojis:
    app = AppCoverEmojis(9, clock=clock or Clock(), sleep=AsyncMock())
    app.bot = bot or FakeBot()
    app.ready = True
    return app


async def png(_key):
    return b"\x89PNG"


async def allow(_key):
    return None


def live_none():
    return frozenset()


def test_the_queue_rotates_between_servers_and_deduplicates():
    app = app_with()
    for key in ("1" * 20, "2" * 20, "3" * 20):
        app.enqueue(GID, key)
    app.enqueue(OTHER, "4" * 20)
    app.enqueue(OTHER, "4" * 20)

    order = [app.next_item() for _ in range(5)]

    assert order == [(GID, "1" * 20), (OTHER, "4" * 20), (GID, "2" * 20), (GID, "3" * 20), None]


@pytest.mark.asyncio
async def test_a_server_past_its_daily_budget_waits_for_the_next_day():
    clock = Clock()
    app = app_with(clock=clock)
    for i in range(GUILD_DAILY_BUDGET):
        assert await app.create(GID, f"{i:020x}", png, live_none, allow) == "created"

    assert app.enqueue(GID, "f" * 20) == "budget"
    assert app.enqueue(OTHER, "f" * 20) is None
    clock.now += 86400
    assert app.enqueue(GID, "e" * 20) is None


@pytest.mark.asyncio
async def test_at_the_cap_an_orphan_is_evicted_but_never_one_created_within_the_hour():
    bot = FakeBot()
    app = app_with(bot)
    now_ms = int(NOW * 1000)
    app.index = {plc_name(f"{i:020x}"): IndexEntry(i + 1, now_ms - 60_000, now_ms) for i in range(PLC_CAP)}

    assert await app.create(GID, "f" * 20, png, live_none, allow) == "cap"
    assert bot.deleted == []

    old_ms = now_ms - 7_200_000
    app.index[plc_name("0" * 20)] = IndexEntry(1, old_ms, old_ms)
    assert await app.create(GID, "f" * 20, png, live_none, allow) == "created"
    assert bot.deleted == [1] and app.enqueue(GID, "0" * 20) == "cooldown"


@pytest.mark.asyncio
async def test_a_429_waits_retry_after_and_puts_the_key_back_in_front():
    bot = FakeBot()
    app = app_with(bot)
    bot.create_error = erro_http(429, retry_after=7.0)

    assert await app.create(GID, LIVE, png, live_none, allow) == "rate_limited"
    app._sleep.assert_awaited_once_with(7.0)
    assert app.next_item() == (GID, LIVE)


@pytest.mark.asyncio
async def test_a_400_name_taken_adopts_the_id_from_a_fresh_listing():
    bot = FakeBot(emojis=[listed(plc_name(LIVE))])
    app = app_with(bot)
    bot.create_error = erro_http(400, codigo=50035)

    assert await app.create(GID, LIVE, png, live_none, allow) == "name_taken"
    assert app.emoji(LIVE) == f"<:{plc_name(LIVE)}:{bot.emojis[0].id}>"


@pytest.mark.asyncio
async def test_other_upload_failures_stop_after_three_tries_a_day():
    bot = FakeBot()
    app = app_with(bot)
    for _ in range(3):
        bot.create_error = erro_http(500)
        assert await app.create(GID, LIVE, png, live_none, allow) == "upload"
        app.next_item()

    assert app.enqueue(GID, LIVE) == "tries"


@pytest.mark.asyncio
async def test_an_oversized_png_is_never_uploaded():
    bot = FakeBot()

    async def huge(_key):
        return b"x" * (256 * 1024 + 1)

    assert await app_with(bot).create(GID, LIVE, huge, live_none, allow) == "too_big"
    assert bot.created == []


# ---------------------------------------------------------------------- store: deletes de verdade nos dois bancos


@pytest.mark.asyncio
async def test_local_database_deletes_states_refs_and_guilds_for_real(tmp_path):
    store = CoverStore(LocalDatabase(str(tmp_path / "db")))
    state = CoverState(GID, "jukebox", "n", "u", LIVE, NOW, NOW)
    await store.save_state("s1", state)
    await store.save_state("s2", state)
    await store.save_ref(LIVE, RefRecord(frozenset({GID}), GID, NOW, NOW))
    await store.set_guild(GID, ALLOWED, NOW)

    assert await store.delete_states(["s1", "s1", "nada"]) == 1
    assert await store.delete_refs([LIVE]) == 1
    assert await store.remove_guild(GID) == 1

    assert list((await store.states())[0]) == ["s2"]
    assert await store.refs() == {} and await store.guilds() == {}


@pytest.mark.asyncio
async def test_mongo_deletes_by_id_with_in_and_never_by_filter():
    table = SimpleNamespace(delete_many=AsyncMock(return_value=SimpleNamespace(deleted_count=2)))
    database = MongoDatabase.__new__(MongoDatabase)
    database.cache = TTLCache(maxsize=10, ttl=300)
    database._connect = {COVERS_DB: {STATES: table}}

    assert await CoverStore(database).delete_states(["s1", "s2", "s1"]) == 2
    table.delete_many.assert_awaited_once_with({"_id": {"$in": ["s1", "s2"]}})


# ---------------------------------------------------------------------- do render à criação (§4.3)


class FakeSource:
    """``PlaylistCoverSource`` falsa: pixels fixos, sem rede."""

    def __init__(self, pixels: bytes | None = b"\x07" * 172_800):
        self.calls = 0
        self.value = pixels

    async def pixels(self, source):
        from empiremuse.utils.music.cover_fetch import CoverError

        self.calls += 1
        if self.value is None:
            raise CoverError("status")
        return self.value


@pytest.mark.asyncio
async def test_a_render_schedules_the_fetch_and_the_creation_without_waiting(tmp_path):
    bot = FakeBot()
    service, _db = await make_service(tmp_path, bots=[bot])
    service.source = FakeSource()
    await service.load()
    bot.pool = SimpleNamespace(playlist_covers=service)

    assert playlist_emoji(bot, GID, PLAYLIST, "▶️") == "▶️"  # primeiro a reserva (C4)
    key = await service.fetch(GID, "jukebox", PLAYLIST.name, PLAYLIST.url)
    app = registry()[9]
    item = app.next_item()
    code = await app.create(*item, service.png_for, service.live_keys, service.creation_refused)

    assert key is not None and code == "created" and bot.created == [plc_name(key)]
    assert playlist_emoji(bot, GID, PLAYLIST, "▶️").startswith(f"<:{plc_name(key)}:")
    assert (await service.store.ref(key)).guilds == frozenset({GID})
    assert await service.fetch(GID, "jukebox", PLAYLIST.name, PLAYLIST.url) == key  # dentro da hora: sem nova busca
    assert service.source.calls == 1
    await service.close()


@pytest.mark.asyncio
async def test_a_failed_fetch_keeps_the_reserve_and_retries_only_after_an_hour(tmp_path):
    clock = Clock()
    service, _db = await make_service(tmp_path, bots=[FakeBot()], clock=clock)
    service.source = FakeSource(None)
    await service.load()

    assert await service.fetch(GID, "jukebox", PLAYLIST.name, PLAYLIST.url) is None
    assert await service.fetch(GID, "jukebox", PLAYLIST.name, PLAYLIST.url) is None
    clock.now += 3600
    await service.fetch(GID, "jukebox", PLAYLIST.name, PLAYLIST.url)

    assert service.source.calls == 2


@pytest.mark.asyncio
async def test_without_the_png_in_memory_the_cover_is_redrawn_from_its_playlist(tmp_path):
    service, _db = await make_service(tmp_path, bots=[FakeBot()])
    service.source = FakeSource()
    await service.load()
    key = await service.fetch(GID, "jukebox", PLAYLIST.name, PLAYLIST.url)
    service.png.clear()

    assert await service.png_for(key) is not None
    service.png.clear()
    assert await service.png_for(key) is None  # no máximo uma vez por hora por chave
    assert service.source.calls == 2


@pytest.mark.asyncio
async def test_the_drain_loop_and_the_write_hook_create_the_emoji_in_the_background(tmp_path):
    import asyncio

    bot = FakeBot()
    service, _db = await make_service(tmp_path, bots=[bot])
    service.source = FakeSource()
    await service.load()
    await service.register_bot(bot)

    service.playlists_changed(GID)
    for _ in range(50):
        await asyncio.sleep(0)
        if bot.created:
            break

    assert len(bot.created) == 1
    await service.close()


@pytest.mark.asyncio
async def test_a_load_failure_keeps_everything_in_the_reserve(tmp_path):
    service, db = await make_service(tmp_path, bots=[FakeBot()])
    db.fail_on = "playlist_covers"

    assert await service.load() is False
    assert not service.guild_enabled(GID)


@pytest.mark.asyncio
async def test_owner_list_changes_take_effect_at_once(tmp_path):
    service, _db = await make_service(tmp_path, bots=[FakeBot()])
    await service.load()

    await service.set_guild(GID, "blocked")
    assert not service.guild_enabled(GID)
    await service.set_guild(GID, None)
    assert await service.store.guilds() == {}
    await service.store.block(LIVE, "nsfw", [GID], NOW)
    assert await service.unblock_key(LIVE) is True and await service.unblock_key(LIVE) is False
