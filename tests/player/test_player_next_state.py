"""O estado que o resultado de uma ação carrega: a música seguinte de verdade, ou ``pending`` enquanto o player ainda a escolhe."""

import asyncio
from types import SimpleNamespace

import pytest

from empiremuse.player.call import voice_guild
from empiremuse.player.results import Actor, Done, Refused, Voted
from empiremuse.utils.music.models import LavalinkPlayer, player_playback
from tests.support.live_world import LiveWorld, join_pools
from tests.support.player_world import Player, World, song

pytestmark = pytest.mark.critical


class LoadingPlayer(Player):
    """Como o player de verdade: ``process_next`` só abre a tarefa que escolhe a próxima, e a atual fica até ela carregar."""

    track_load_task = None
    _new_node_task = None

    async def process_next(self, inter=None, force_np=False, start_paused=False):
        self.gate = asyncio.Event()
        if self.track_load_task is not None:
            self.track_load_task.cancel()
        self.track_load_task = asyncio.get_running_loop().create_task(self._load())

    async def _load(self):
        await self.gate.wait()
        self.current = self.last_track = self.queue.popleft() if self.queue else None
        self.started_by = asyncio.current_task()

    async def loaded(self):
        self.gate.set()
        await self.track_load_task


def world(**kw):
    return World(1, movers={1}, player=LoadingPlayer, queue=[song("b"), song("c")], **kw)


async def act(room, name):
    if name == "back":
        room.player.played.append(song("antes"))
    if name == "queue_jump":
        return await room.do.queue_jump(Actor(1), "c")
    if name == "vote_skip":
        return await room.do.vote_skip(Actor(1))
    return await getattr(room.do, name)(Actor(1))


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["skip", "back", "queue_jump", "vote_skip"])
async def test_the_ended_song_is_never_given_as_the_next(name):
    room = world()

    result = await act(room, name)

    assert (result.track_id, result.queue_version, result.pending) == (None, None, True)
    await room.player.loaded()


@pytest.mark.asyncio
async def test_what_does_not_change_the_song_carries_the_state_of_now():
    room = world()
    await room.do.skip(Actor(1))
    await room.player.loaded()

    paused = await room.do.pause(Actor(1))
    again = await room.do.queue_shuffle(Actor(1))

    assert (paused.track_id, paused.queue_version, paused.pending) == ("b", room.player.queue.version, False)
    assert isinstance(again, Refused)


@pytest.mark.asyncio
async def test_a_task_that_still_draws_the_song_of_now_does_not_hide_it():
    room = world()
    room.player.started_by = room.player.track_load_task = asyncio.create_task(asyncio.Event().wait())

    paused = await room.do.pause(Actor(1))

    assert (paused.track_id, paused.pending) == ("atual", False)
    room.player.track_load_task.cancel()


@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_song_that_did_not_start_is_pending_until_the_player_recovers(monkeypatch):
    """O começo da música de verdade falha no nó: durante a espera antes da próxima, a que falhou não sai como a atual."""
    waiting, end = asyncio.Event(), asyncio.Event()

    async def wait(_seconds):
        waiting.set()
        await end.wait()

    async def starts(player, _req):
        player.current, player.started_by, player.locked = song("falha"), asyncio.current_task(), False
        raise ConnectionError

    async def goes_on(*_):
        return False

    for name in ("_pn_pre_checks", "_pn_next_track", "_pn_sources", "_pn_native", "_pn_encoded"):
        monkeypatch.setattr(player_playback, name, goes_on)
    monkeypatch.setattr(player_playback, "_pn_start", starts)
    monkeypatch.setattr(player_playback, "asyncio", SimpleNamespace(sleep=wait))
    room = World(1, movers={1}, auto_pause=False, track_load_task=None, _new_node_task=None)
    room.bot.get_cog = lambda _: None
    room.player.track_load_task = asyncio.create_task(LavalinkPlayer._process_next(room.player))
    await waiting.wait()

    louder = await room.do.volume(Actor(1), 40)
    end.set()
    await room.player.track_load_task

    assert (louder.track_id, louder.pending) == (None, True)


@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_player_that_recovers_from_a_failed_song_is_pending():
    """A falha que o nó avisa tira a música atual e trava o player até ele tentar de novo."""
    room = World(1, movers={1}, current=None, locked=True)

    result = await room.do.autoplay(Actor(1), on=True)

    assert (result.track_id, result.pending) == (None, True)


@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_second_action_while_the_next_loads_does_not_give_the_ended_song():
    room = world()
    await room.do.skip(Actor(1))

    louder = await room.do.volume(Actor(1), 40)
    await room.player.loaded()
    after = await room.do.volume(Actor(1), 50)

    assert (louder.track_id, louder.queue_version, louder.pending) == (None, None, True)
    assert (after.track_id, after.pending) == ("b", False)


@pytest.mark.asyncio
async def test_a_player_without_a_node_says_that_the_next_is_pending():
    room = world()

    async def waits_for_a_node(inter=None, force_np=False, start_paused=False):
        room.player._new_node_task = asyncio.get_running_loop().create_task(asyncio.Event().wait())

    room.player.process_next = waits_for_a_node

    assert (await room.do.skip(Actor(1))).pending is True
    room.player._new_node_task.cancel()


@pytest.mark.asyncio
async def test_a_vote_still_open_and_the_end_of_the_player():
    room = World(3, requester=2, player=LoadingPlayer)
    voted = await room.do.skip(Actor(1))
    ended = await World(1, player=LoadingPlayer).do.stop(Actor(1))

    assert voted == Voted("skip", 1, 2, False, "atual", room.player.queue.version)
    assert isinstance(ended, Done)
    assert (ended.track_id, ended.queue_version, ended.pending) == (None, None, False)


@pytest.mark.asyncio
async def test_a_song_asked_with_nothing_playing_is_pending_until_it_loads():
    room = World(1, current=None, player=LoadingPlayer)

    result = await room.service.enqueue(Actor(1, guild_id=1), [song("nova")])

    assert (result.fields["added"], result.pending, result.track_id) == (1, True, None)
    await room.player.loaded()


@pytest.mark.asyncio
@pytest.mark.parametrize(("surface", "redraws"), [("panel", True), ("activity", True), ("command", False)])
async def test_an_action_from_a_screen_redraws_the_message_of_the_player(surface, redraws):
    room = World(1)

    await room.do.volume(Actor(1, surface), 40)

    assert room.player.update is redraws


@pytest.mark.regression
def test_an_old_cache_does_not_choose_the_server():
    old, here = LiveWorld((1,), guild_id=1), LiveWorld((1,), guild_id=2)
    pool = join_pools(old, here)
    for world_ in (old, here):
        world_.bot.guilds = [world_.guild]
    old.gateway = False

    chosen = voice_guild(pool, 1)
    here.leave(1)

    assert chosen == 2
    assert voice_guild(pool, 1) == 1  # só o cache velho a vê: quem traz o bot responde ``bot_unavailable``


@pytest.mark.asyncio
@pytest.mark.regression
async def test_only_an_old_cache_sees_the_person():
    old = LiveWorld((1,), current=None)
    old.without_player()
    old.gateway = False

    assert await old.service.enqueue(Actor(1, "panel"), [song("nova")]) == Refused("bot_unavailable")


@pytest.mark.asyncio
@pytest.mark.regression
async def test_reconnect_failure_interrupts_selection_before_dequeue():
    from unittest.mock import AsyncMock, MagicMock

    from empiremuse.utils.music.models.playback_steps import _pn_pre_checks

    player = MagicMock(is_connected=True, channel_purged=True)
    player.bot.wait_until_ready = AsyncMock()
    player.guild.me.voice = None
    player.connect = AsyncMock(side_effect=ConnectionError)
    with pytest.raises(ConnectionError):
        await _pn_pre_checks(player, None)
