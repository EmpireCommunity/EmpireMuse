"""Follow-ups do PR 295 (ícone da playlist pela capa), uma regressão por mudança de comportamento:

- bot do pool fechado de vez não segura o coletor; a pausa por bot não pronto avisa uma vez ao parar e uma ao voltar;
- criação adiada registrada uma vez por chave e motivo a cada hora; aviso do resolvedor limitado;
- a rechecagem antes do delete relê a origem no banco (uso por outro processo);
- URL sem plataforma conhecida não busca de novo a cada hora;
- o expurgo redesenha uma vez o painel fixo dos servidores que tinham capa;
- as coleções da capa não ocupam o cache de documentos;
- o encerramento do pool só registra o tipo do erro; o oEmbed do ``/play`` codifica a URL e não segue redirect.

Dublês de ``test_playlist_cover_service``; relógio injetado, sem ``sleep`` real.
"""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import yarl

from empiremuse.rules.playlist_cover import GC_GRACE_S, CoverState, plc_name, state_id, url_hash
from empiremuse.rules.playlists import Playlist
from empiremuse.utils.music.playlist_cover_emojis import registry
from empiremuse.utils.music.playlist_cover_service import WARN_EVERY_S, playlist_emoji
from empiremuse.utils.music.playlist_cover_store import COVERS_DB, REFS, STATES, RefRecord
from tests.utils.test_playlist_cover_service import (  # noqa: F401 - clean_registry é fixture autouse
    GID,
    LIVE,
    NOW,
    ORPHAN,
    OTHER,
    PLAYLIST,
    Clock,
    FakeBot,
    clean_registry,
    listed,
    make_service,
    with_live_state,
)

pytestmark = pytest.mark.regression

COVER_LOGGER = "empiremuse.utils.music.playlist_cover_service"


def records(caplog, text: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == COVER_LOGGER and text in r.getMessage()]


# ---------------------------------------------------------------------- coletor e bots do pool


@pytest.mark.critical
@pytest.mark.asyncio
async def test_a_closed_bot_never_holds_the_collector(tmp_path):
    bot = FakeBot(emojis=[listed(plc_name(ORPHAN))])
    closed = FakeBot(app_id=10, guilds=())
    closed.ready = False
    closed.is_closed = lambda: True
    service, _db = await make_service(tmp_path, bots=[bot, closed])
    await with_live_state(service)
    service._unreferenced_since[ORPHAN] = NOW - 2 * GC_GRACE_S

    assert await service.collect() == 1 and bot.emojis == []


@pytest.mark.critical
@pytest.mark.asyncio
async def test_with_every_pool_bot_closed_nothing_is_collected(tmp_path):
    bot = FakeBot(emojis=[listed(plc_name(ORPHAN))])
    service, _db = await make_service(tmp_path, bots=[bot])
    await with_live_state(service)
    service._unreferenced_since[ORPHAN] = NOW - 2 * GC_GRACE_S
    bot.is_closed = lambda: True

    assert await service.collect() == 0 and bot.deleted == []


@pytest.mark.asyncio
async def test_a_pause_by_a_bot_that_is_not_ready_warns_once_and_once_again_on_resume(tmp_path, caplog):
    bot = FakeBot()
    service, _db = await make_service(tmp_path, bots=[bot])
    await with_live_state(service)
    bot.ready = False

    with caplog.at_level(logging.INFO, logger=COVER_LOGGER):
        for _ in range(3):
            await service.collect()
        bot.ready = True
        await service.collect()
        await service.collect()

    assert len(records(caplog, "coletor pausado")) == 1
    assert len(records(caplog, "coletor retomado")) == 1


@pytest.mark.critical
@pytest.mark.asyncio
async def test_the_recheck_rereads_the_origin_a_use_by_another_process_keeps_the_emoji(tmp_path):
    bot = FakeBot(emojis=[listed(plc_name(ORPHAN))])
    service, _db = await make_service(tmp_path, bots=[bot])
    await with_live_state(service)
    service._unreferenced_since[ORPHAN] = NOW - 2 * GC_GRACE_S
    other_process = RefRecord(frozenset({OTHER}), OTHER, NOW, NOW)  # gravada depois da varredura deste processo
    service.store.ref = AsyncMock(return_value=other_process)

    assert await service.collect() == 0
    service.store.ref = AsyncMock(side_effect=TimeoutError("banco fora"))
    assert await service.collect() == 0
    assert bot.deleted == []


# ---------------------------------------------------------------------- logs repetidos


@pytest.mark.asyncio
async def test_a_deferred_creation_is_logged_once_per_key_and_reason_an_hour(tmp_path, caplog):
    clock = Clock()
    service, _db = await make_service(tmp_path, bots=[FakeBot()], clock=clock)
    app = registry()[9]
    app._evicted[LIVE] = NOW  # recém-despejada: cada render recusa com "cooldown"

    with caplog.at_level(logging.INFO, logger=COVER_LOGGER):
        for _ in range(5):
            service._enqueue(app, GID, LIVE)
        clock.now += 1800
        app._evicted[LIVE] = clock.now
        service._enqueue(app, GID, LIVE)
        clock.now += 1800
        service._enqueue(app, GID, LIVE)

    assert len(records(caplog, "criação adiada")) == 2
    await service.close()


@pytest.mark.asyncio
async def test_a_persistent_resolver_defect_warns_once_per_window(tmp_path, caplog):
    bot = FakeBot()
    clock = Clock()
    service, _db = await make_service(tmp_path, bots=[bot], clock=clock)
    bot.pool = SimpleNamespace(playlist_covers=service)
    service.resolve = MagicMock(side_effect=RuntimeError("defeito"))

    with caplog.at_level(logging.WARNING, logger=COVER_LOGGER):
        for _ in range(25):
            assert playlist_emoji(bot, GID, PLAYLIST, "▶️") == "▶️"
        clock.now += WARN_EVERY_S
        playlist_emoji(bot, GID, PLAYLIST, "▶️")

    assert len(records(caplog, "resolvedor falhou")) == 2


# ---------------------------------------------------------------------- busca de URL sem plataforma


@pytest.mark.asyncio
async def test_a_url_without_a_known_platform_is_not_fetched_again_every_hour(tmp_path):
    bot = FakeBot()
    clock = Clock()
    unknown = Playlist(1, "Rock", "", (), "https://artista.bandcamp.com/album/x")
    service, _db = await make_service(tmp_path, bots=[bot], playlists=(unknown,), clock=clock)
    await service.load()
    sid = state_id(GID, "jukebox", unknown.name)

    assert service.cover_emoji(bot, GID, unknown) is None and service._fetching == {sid}
    service._fetching.clear()
    assert await service.fetch(GID, "jukebox", unknown.name, unknown.url) is None
    clock.now += 8 * 86400  # passou a hora e a rechecagem de 7 dias
    service.cover_emoji(bot, GID, unknown)
    stays = set(service._fetching)
    service.cover_emoji(bot, GID, unknown._replace(url="https://outro.bandcamp.com/album/y"))

    assert stays == set() and service._fetching == {sid}  # só a URL nova busca de novo
    await service.close()


# ---------------------------------------------------------------------- expurgo e painel fixo


@pytest.mark.asyncio
async def test_the_purge_redraws_the_fixed_panel_of_servers_with_a_cover_once(tmp_path):
    service, _db = await make_service(tmp_path, bots=[FakeBot(guilds=(GID, OTHER))], enabled=False)
    await with_live_state(service)
    without = CoverState(OTHER, "jukebox", "n", url_hash("u"), None, NOW, NOW)
    service.states = {**service.states, "sem capa": without}
    refresh = MagicMock()
    service.pool.servers.playlists.refresh_idle = refresh

    await service.collect()
    await service.collect()

    assert [call.args for call in refresh.call_args_list] == [(GID,)]


# ---------------------------------------------------------------------- banco


@pytest.mark.asyncio
async def test_cover_writes_stay_out_of_the_document_cache(tmp_path):
    service, db = await make_service(tmp_path, bots=[FakeBot()])
    db.cache[f"{COVERS_DB}:{STATES}:s1"] = {"velho": True}

    await service.store.save_state("s1", CoverState(GID, "jukebox", "n", "u", LIVE, NOW, NOW))
    await service.store.save_ref(LIVE, RefRecord(frozenset({GID}), GID, NOW, NOW))

    assert not [key for key in db.cache if key.split(":")[:2] in ([COVERS_DB, STATES], [COVERS_DB, REFS])]
    assert list((await service.store.states())[0]) == ["s1"]


# ---------------------------------------------------------------------- encerramento e /play


@pytest.mark.asyncio
async def test_the_pool_shutdown_logs_only_the_type_when_the_covers_fail_to_close(caplog):
    from empiremuse.utils.client import BotPool

    pool = SimpleNamespace(
        heartbeat_task=None,
        logs_task=None,
        update_watch_task=None,
        version_check_task=None,
        playlist_icons_task=None,
        helper_watch_tasks=set(),
        jukebox_panel=None,
        i18n=SimpleNamespace(close=lambda: None),
        get_all_bots=lambda: [],
        lavalink_instance=None,
        usage=None,
        user_bans=None,
        radio=None,
        playlist_covers=SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("detalhe-interno"))),
    )

    with caplog.at_level(logging.WARNING):
        await BotPool.shutdown(pool)

    failed = [r for r in caplog.records if "ícone de playlist" in r.getMessage()]
    assert len(failed) == 1 and failed[0].exc_info is None
    assert "RuntimeError" in failed[0].getMessage() and "detalhe-interno" not in caplog.text


class Response:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return {"thumbnail_url": "https://i.ytimg.com/vi/x/hqdefault.jpg"}


@pytest.mark.critical
@pytest.mark.asyncio
async def test_the_play_oembed_encodes_the_user_url_and_never_follows_a_redirect():
    from empiremuse.music_cog.play_enqueue import PlayEnqueueMixin

    get = MagicMock(return_value=Response())
    bot = SimpleNamespace(is_owner=AsyncMock(return_value=False), session=SimpleNamespace(get=get))
    tracks = SimpleNamespace(tracks=[SimpleNamespace(info={"sourceName": "youtube"})], data={"playlistInfo": {}})
    query = "https://www.youtube.com/watch?v=a&list=PLabc&index=2&url=https://evil.example"
    req = SimpleNamespace(bot=bot, image_file=None, inter=SimpleNamespace(author=1), query=query, tracks=tracks)

    await PlayEnqueueMixin._play_playlist_artwork(None, req)

    (url,), kwargs = get.call_args
    assert isinstance(url, yarl.URL) and (url.host, url.path) == ("www.youtube.com", "/oembed")
    assert list(url.query.items()) == [
        ("url", "https://www.youtube.com/playlist?list=PLabc&index=2&url=https://evil.example")
    ]
    assert kwargs == {"allow_redirects": False}
    assert tracks.data["playlistInfo"]["thumb"] == "https://i.ytimg.com/vi/x/hqdefault.jpg"
