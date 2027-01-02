"""A música bloqueada pelo dono (Alto): não toca por nenhum caminho, sai uma vez só e nunca para o player. O player, as etapas e o banco são os
de verdade; o nó, o Discord e a busca do áudio são dublês."""

import asyncio
import logging
from collections import deque
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from empiremuse.cogs.player_resume import PlayerSession
from empiremuse.player.control_lock import ControlLock
from empiremuse.utils.db import LocalDatabase
from empiremuse.utils.music.models import LavalinkPlayer, LavalinkTrack, PartialTrack, playback_steps, player_events
from empiremuse.utils.music.models.next_song import choose_song
from empiremuse.utils.radio.jukebox_station import StationNext
from empiremuse.utils.track_blocklist import BLOCKLIST_DB, BlocklistUnavailable, TrackBlocklist
from tests.support.taste_world import TasteWorld, link_of

pytestmark = [pytest.mark.critical, pytest.mark.asyncio]

NAME = "Nome Que Não Vai Ao Log"


def video(uid, **info):
    fields = dict(title=NAME, author="Artista", length=200_000, isStream=False, artworkUrl="", sourceName="youtube")
    fields |= {"identifier": uid, "uri": f"https://www.youtube.com/watch?v={uid}", **info}
    return LavalinkTrack(id_=f"enc:{uid}", info=fields, requester=1)


def by_name(uid, *, autoplay=False, **fields):
    """Uma faixa do Spotify, que o nó toca com o vídeo ``uid`` do YouTube."""
    track = PartialTrack(
        title=NAME, author="Artista", source_name="spotify", identifier=f"sp{uid}", requester=1, autoplay=autoplay
    )
    track.info.update(fields)
    return track


class Node:
    """Diz que áudio é cada ``encoded`` e guarda o que recebeu para tocar."""

    version, identifier, is_available, prefer_youtube_native_playback = 4, "n", True, True
    info = {"sourceManagers": ["youtube"]}

    def __init__(self):
        self.sent, self.decoded, self.down = [], [], False

    async def update_player(self, guild_id, data, replace=False, **_):
        self.sent.append(data)

    async def build_track(self, encoded):
        self.decoded.append(encoded)
        if self.down:
            raise ConnectionError(encoded)
        return NS(info={"sourceName": "youtube", "identifier": encoded.removeprefix("enc:")})

    @property
    def played(self):
        return [data["encodedTrack"] for data in self.sent if data.get("encodedTrack")]


class Room:
    """Um ``LavalinkPlayer`` numa call, com o ``process_next`` e as etapas reais."""

    def __init__(self, folder, monkeypatch, *queue, **state):
        self.node, self.resolved, self.idle = Node(), [], 0
        database = LocalDatabase(str(folder))
        self.pool = NS(database=database, partial_track_cache={}, get_all_bots=lambda: [self.bot])
        self.blocklist = self.pool.track_blocklist = TrackBlocklist(self.pool, clock=lambda: 1_800_000_000.0)
        guild = NS(id=7, me=NS(voice=True))
        loop = NS(create_task=lambda job: asyncio.get_running_loop().create_task(job))
        self.bot = NS(pool=self.pool, loop=loop, wait_until_ready=AsyncMock(), config={"IDLE_TIMEOUT": 60})
        self.bot.dispatch, self.bot.user = Mock(), NS(id=900)
        player = self.player = object.__new__(LavalinkPlayer)
        fields = dict(bot=self.bot, node=self.node, guild_id=7, queue=deque(queue), played=deque(), volume=100)
        fields |= dict(queue_autoplay=deque(), current=None, current_encoded=None, last_track=None, loop=False)
        fields |= dict(locked=False, is_closing=False, paused=False, auto_pause=False, network_paused=False)
        fields |= dict(autoplay=False, keep_connected=False, controller_mode=True, static=False, channel_purged=True)
        fields |= dict(radio_mode=None, radio_epoch=0, station=None, native_yt=True, filters={}, extra_info={})
        fields |= dict(idle_task=None, text_channel=None, last_position=0, last_update=0, is_previows_music=False)
        fields |= dict(control_lock=ControlLock(), channel_id=5, _last_guild=guild, track_load_task=None)
        for name, value in {**fields, **state}.items():
            setattr(player, name, value)
        self.bot.music = NS(players={7: player})

        async def resolve(_self, track, force=False):
            uid = track.identifier.removeprefix("sp")
            self.resolved.append(uid)
            track.id = None if uid == "nada" else f"enc:{uid}"

        async def idling(_self):
            self.idle += 1

        async def nothing(*args, **kwargs):
            return None

        quiet = ("process_hint", "set_command_log", "song_started", "song_resumed")
        fakes = {name: lambda *args, **kwargs: None for name in quiet}
        fakes |= dict(resolve_track=resolve, idling_mode=idling, invoke_np=nothing, connect=nothing)
        fakes |= dict(is_connected=True, guild=guild)
        for name, value in fakes.items():
            monkeypatch.setattr(LavalinkPlayer, name, value)
        monkeypatch.setattr(playback_steps, "song_art", lambda: NS(fill=nothing))
        self.sleep = asyncio.sleep
        for module in (playback_steps, player_events):
            fast = NS(**{name: getattr(asyncio, name) for name in ("current_task", "CancelledError")}, sleep=nothing)
            monkeypatch.setattr(module, "asyncio", fast)

    async def block(self, *uids):
        for uid in uids:
            await self.blocklist.add(f"youtube:{uid}", "", "copyright")

    async def settle(self):
        """Até nenhuma tarefa do player andar: uma volta sem fim estoura aqui."""
        for _ in range(300):
            await self.sleep(0)
        assert self.player.track_load_task is None or self.player.track_load_task.done()

    async def next(self):
        await self.player.process_next()
        await self.settle()


@pytest.fixture
def room(tmp_path, monkeypatch):
    return lambda *queue, **state: Room(tmp_path, monkeypatch, *queue, **state)


# ---------------------------------------------------------------------- antes de tocar


async def test_a_blocked_song_is_skipped_once_and_the_next_plays(room):
    here = room(video("ruim"), video("boa"))
    await here.block("ruim")

    await here.next()

    assert here.node.played == ["enc:boa"]
    assert not here.player.queue and not here.player.played


async def test_an_isrc_blocks_the_same_recording_on_another_site_but_never_the_same_name(room):
    here = room(video("a", isrc="GBARL9300135"), video("b", isrc="GBARL9300136"))
    await here.blocklist.add("spotify:x", "GBARL9300135", "copyright")

    await here.next()

    assert here.node.played == ["enc:b"]


async def test_a_player_that_saves_resources_does_not_take_a_blocked_song(room, monkeypatch):
    """Sem ninguém na call o nó não recebe nada: só a primeira conferência vê a faixa."""
    here = room(video("ruim"), video("boa"), auto_pause=True)
    here.node.on_event = AsyncMock()
    monkeypatch.setattr(LavalinkPlayer, "start_auto_skip", lambda self: None)
    await here.block("ruim")

    await here.next()

    assert here.player.current.identifier == "boa" and here.node.played == []


async def test_a_blocked_song_of_a_station_leaves_its_pool(room):
    here = room(station=NS())
    drawn = by_name("ruim", autoplay=True)
    jukebox = NS(station_track_failed=Mock(), next_station_track=AsyncMock())
    jukebox.next_station_track.side_effect = [(StationNext.TRACK, drawn), (StationNext.SUPERSEDED, None)]
    here.pool.radio = NS(jukebox=jukebox)
    await here.block("ruim")

    await here.next()

    jukebox.station_track_failed.assert_called_once_with(here.player, drawn)
    assert here.node.played == []


@pytest.mark.parametrize("loop", [False, "current", "queue"])
async def test_a_queue_or_loop_with_only_blocked_songs_ends_like_an_empty_one(room, loop):
    playing = video("ruim")
    here = room(video("ruim"), video("ruim2"), loop=loop, current=playing, last_track=playing)
    await here.block("ruim", "ruim2")

    await here.player.track_end()  # a repetição devolve a que tocava à fila
    await here.next()

    assert (here.node.played, here.idle, list(here.player.queue)) == ([], 1, [])


async def test_songs_whose_audio_is_blocked_are_resolved_once_each_and_the_player_rests(room):
    here = room(*[by_name("ruim") for _ in range(4)])
    await here.block("ruim")

    await here.next()

    assert here.resolved == ["ruim"] * 4  # um de cada item, nunca o mesmo de novo
    assert (here.node.played, here.idle, list(here.player.queue)) == ([], 1, [])


async def test_the_audio_found_for_an_allowed_song_plays(room):
    here = room(by_name("ruim"), by_name("boa"))
    await here.block("ruim")

    await here.next()

    assert here.node.played == ["enc:boa"]


async def test_autoplay_that_only_brings_blocked_songs_stops_like_one_that_found_nothing(room, monkeypatch):
    here = room(autoplay=True)
    await here.block("ruim")
    asked = []

    async def suggestion(_self):
        asked.append(1)
        return by_name("ruim", autoplay=True)

    monkeypatch.setattr(LavalinkPlayer, "get_autoqueue_tracks", suggestion)
    await here.next()

    assert (len(asked), here.node.played, here.idle) == (playback_steps.BLOCKED_IN_A_ROW_MAX, [], 1)


@pytest.mark.parametrize("blocked", [("Parecida",), ("Parecida", "Outra", "Terceira")])
async def test_autoplay_never_picks_a_blocked_song(tmp_path, blocked):
    world = TasteWorld(similar={"Agora": ["Parecida", "Outra", "Terceira"]})
    world.pool.database = LocalDatabase(str(tmp_path))
    world.pool.track_blocklist = TrackBlocklist(world.pool)
    for title in blocked:
        await world.pool.track_blocklist.add(f"deezer:{link_of(title).rpartition('/')[2]}", "", "other")

    choice = await choose_song(world.player, world.player.current, world.player.taste_rng)

    assert (choice.track is None) is (len(blocked) == 3)
    assert choice.track is None or choice.track.info["title"] not in blocked


# ---------------------------------------------------------------------- a lista nunca para o player


async def test_a_node_that_cannot_say_what_the_audio_is_does_not_stop_the_player(room, caplog):
    here = room(by_name("ruim"))
    await here.block("ruim")
    here.node.down = True

    await here.next()

    assert here.node.played == ["enc:ruim"]
    assert "ConnectionError" in caplog.text and "enc:" not in caplog.text


async def test_without_the_database_the_bot_starts_and_the_list_arrives_later(room, monkeypatch):
    here = room(video("ruim"), video("boa"))
    await here.block("ruim")
    again = TrackBlocklist(here.pool)
    here.pool.track_blocklist, database, here.pool.database = again, here.pool.database, NS(query_data=AsyncMock())
    here.pool.database.query_data.side_effect = ConnectionError
    monkeypatch.setattr("empiremuse.utils.track_blocklist.RETRY_S", 0.05)

    await again.boot(wait_s=0.01)
    await here.next()
    assert (again.loaded, here.node.played) == (False, ["enc:ruim"])

    here.pool.database = database
    await asyncio.wait_for(again._loading, 5)
    await here.settle()
    assert again.loaded and here.node.played == ["enc:ruim", "enc:boa"]  # a que tocava sai
    again.stop()


async def test_a_database_that_fails_later_keeps_the_copy_in_memory(room):
    here = room(video("ruim"), video("boa"))
    await here.block("ruim")
    here.pool.database = NS(update_data=AsyncMock(side_effect=OSError), delete_many=AsyncMock(side_effect=OSError))

    for change in (here.blocklist.add("youtube:boa", "", "other"), here.blocklist.remove("youtube:ruim")):
        with pytest.raises(BlocklistUnavailable):
            await change
    await here.next()

    assert here.node.played == ["enc:boa"]


async def test_the_list_survives_a_restart_and_an_unreadable_entry(room):
    here = room()
    await here.blocklist.add("spotify:x", "GBARL9300135", "illegal")
    await here.pool.database.update_data("sem-chave", {"reason": "other"}, db_name=BLOCKLIST_DB, collection="global")
    stored = {doc["_id"]: doc for doc in await here.pool.database.query_data(BLOCKLIST_DB, collection="global")}
    again = TrackBlocklist(here.pool)

    await again.boot()

    assert again.listed() == here.blocklist.listed() and again.refuses(video("y", isrc="GBARL9300135"))
    assert set(stored["spotify:x"]) == {"_id", "isrc", "reason", "at"}  # nem pessoa nem título
    assert await again.remove("spotify:x") and not await again.remove("spotify:x")
    assert not again.refuses(video("y", isrc="GBARL9300135"))


async def test_only_ids_reach_the_log(room, caplog):
    caplog.set_level(logging.DEBUG, logger="empiremuse")
    here = room(video("ruim"), by_name("ruim"), video("boa"))
    await here.block("ruim")
    await here.blocklist.add("soundcloud:artista-segredo/nome", "", "other")

    await here.next()
    await here.blocklist.remove("youtube:ruim")

    assert "youtube:ruim" in caplog.text
    assert not [word for word in (NAME, "Artista", "segredo") if word in caplog.text]


async def test_live_radio_is_out_of_scope(room, monkeypatch):
    here = room()
    await here.block("ruim")
    monkeypatch.setattr("empiremuse.utils.track_blocklist.is_live", lambda track: True)

    assert not here.blocklist.refuses(video("ruim"))
    assert not await here.blocklist.refuses_sent(here.node, video("ruim"), "enc:ruim")


# ---------------------------------------------------------------------- o que já toca


@pytest.mark.parametrize("loop", [False, "current", "queue"])
async def test_blocking_skips_the_song_where_it_plays_now(room, loop):
    here = room(video("ruim"), video("boa"), loop=loop)
    await here.next()
    await here.block("ruim")

    assert await here.blocklist.skip_playing() == (1, 0)
    await here.settle()

    assert here.node.played == ["enc:ruim", "enc:boa"] and here.player.current.identifier == "boa"
    assert await here.blocklist.skip_playing() == (0, 0)


async def test_a_song_that_plays_through_a_blocked_audio_is_skipped_too(room):
    here = room(by_name("ruim"), video("boa"))
    await here.next()
    await here.block("ruim")

    assert await here.blocklist.skip_playing() == (1, 0)


async def test_a_24h_radio_passes_to_the_next_without_keeping_the_song(room):
    here = room(video("ruim"), video("boa"), loop="queue", radio_id="900:7")
    await here.next()
    await here.block("ruim")

    assert await here.blocklist.skip_playing() == (1, 0)
    await here.settle()

    assert here.node.played == ["enc:ruim", "enc:boa"] and not here.player.queue


@pytest.mark.regression
@pytest.mark.parametrize("radio", [{}, {"radio_id": "900:7"}])
async def test_blocking_a_paused_song_leaves_the_player_paused_on_the_next(room, radio):
    here = room(video("ruim"), video("boa"), **radio)
    await here.next()
    await here.player.set_pause(True)
    await here.block("ruim")

    await here.blocklist.skip_playing()
    await here.settle()

    assert here.player.current.identifier == "boa" and here.player.paused
    assert here.node.sent[-1] == {"paused": True}


async def test_one_broken_player_does_not_keep_the_others_playing(room):
    here = room(video("ruim"), video("boa"))
    await here.next()
    await here.block("ruim")
    here.bot.music.players = {1: NS(), 7: here.player}

    assert await here.blocklist.skip_playing() == (1, 1)


async def test_a_busy_player_that_still_plays_the_song_is_counted_as_missed(room, monkeypatch):
    here = room(video("ruim"))
    await here.next()
    monkeypatch.setattr("empiremuse.utils.track_blocklist.LOCK_WAIT_S", 0.01)

    async with here.player.control_lock.hold(1):
        assert await here.blocklist.skip_playing() == (0, 0)  # toca outra coisa: nem espera a vez
        await here.block("ruim")
        assert await here.blocklist.skip_playing() == (0, 1)


@pytest.mark.parametrize("state", ["locked", "network_paused", "is_closing"])
async def test_a_player_that_is_not_playing_the_song_now_is_left_alone(room, state):
    here = room(video("ruim"), video("boa"))
    await here.next()
    await here.block("ruim")
    setattr(here.player, state, True)

    assert await here.blocklist.skip_playing() == (0, 0)
    assert len(here.player.queue) == 1 and here.player.current.identifier == "ruim"


# ---------------------------------------------------------------------- a retomada da sessão


@pytest.mark.parametrize("paused", [False, True])
@pytest.mark.parametrize("version", [3, 4])
async def test_a_resumed_session_drops_the_blocked_song_and_keeps_the_queue_and_the_pause(room, paused, version):
    here = room(video("ruim"), video("boa"), video("depois"))
    await here.block("ruim")
    here.node.version, orders = version, []

    async def send(**data):
        orders.append(data)

    here.node._send = send
    cog = NS(voice_check=AsyncMock())
    cog.update_player = lambda **kwargs: PlayerSession.update_player(cog, **kwargs)

    await PlayerSession._start_resumed(cog, here.player, NS(id=5), paused, 90_000, True, radio_session=False)
    await here.settle()

    assert here.player.current.identifier == "boa" and here.player.sent_from == 0
    assert [track.identifier for track in here.player.queue] == ["depois"]
    assert here.player.paused is paused
    if version == 4:
        assert here.node.played == ["enc:boa"]
        assert here.node.sent[-1].get("paused") is paused


@pytest.mark.regression
async def test_a_song_without_audio_does_not_end_the_pause(room):
    here = room(by_name("nada"), video("boa"))

    await here.player.process_next(start_paused=True)
    await here.settle()

    assert here.node.played == ["enc:boa"] and here.player.paused


@pytest.mark.regression
async def test_waiting_for_a_node_does_not_end_the_pause(room, monkeypatch):
    here = room(video("boa"))
    down = NS(is_available=False, identifier="fora", players={7: here.player})
    here.player.node, here.player._new_node_task = down, None
    here.player.tr, here.player._voice_state = (lambda key, **fields: key), None
    here.bot.music.get_best_node = lambda ignore_node=None: here.node

    async def change_node(self, identifier=None):
        self.node = here.node

    monkeypatch.setattr(LavalinkPlayer, "change_node", change_node)
    await here.player.process_next(start_paused=True)
    await here.settle()

    assert here.node.played == ["enc:boa"] and here.player.paused


async def test_a_resumed_session_of_an_allowed_song_goes_on_from_where_it_was(room):
    here = room(video("boa"))
    await here.block("ruim")

    await PlayerSession.update_player(
        NS(voice_check=AsyncMock()), here.player, NS(id=5), True, 90_000, has_members=True
    )

    assert here.node.sent[-1] | {"position": 90_000, "paused": True, "encodedTrack": "enc:boa"} == here.node.sent[-1]
