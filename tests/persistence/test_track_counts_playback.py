"""O que o nó tocou de verdade e o que a contagem das mais tocadas faz com isso: as entradas reais do ``LavalinkPlayer`` (tocar, trocar de nó,
retomar, economia de recursos, pausar e fechar), só com o nó de mentira."""

import asyncio
from collections import deque
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from empiremuse import wavelink
from empiremuse.cogs.player_resume import PlayerSession
from empiremuse.utils.db import LocalDatabase
from empiremuse.utils.music.models import LavalinkPlayer, event_steps, playback_steps, player as player_module
from empiremuse.utils.music.models import player_playback
from empiremuse.utils.track_counts import TrackCounts
from tests.support.counts_stage import DAY, NOON, URL, stages
from tests.support.live_world import tune
from tests.support.simulated_loop import simulated_run

pytestmark = [pytest.mark.critical, pytest.mark.regression]


@pytest.fixture
def stage(tmp_path, monkeypatch):
    yield from stages(tmp_path, monkeypatch)


@pytest.fixture
def live(stage, monkeypatch):
    """Um servidor com um ``LavalinkPlayer`` de verdade no lugar do player simples."""
    here = stage()
    world = here.worlds[0]
    player = object.__new__(LavalinkPlayer)
    fields = dict(
        guild_id=world.gid, channel_id=world.channel.id, volume=100, filters={}, extra_info={}, _voice_state={}
    )
    fields.update(paused=False, auto_pause=False, sent_from=None, current=None, current_encoded=None, last_track=None)
    fields.update(last_position=0, last_update=0, loop="current", controller_mode=True, static=False, station=None)
    fields.update(
        auto_skip_track_task=None, locked=False, is_closing=False, autoplay=False, keep_connected=False, radio_mode=None
    )
    fields.update(bot=world.bot, queue=world.player.queue, queue_autoplay=deque(), message=None)
    for name, value in fields.items():
        setattr(player, name, value)
    monkeypatch.setattr(LavalinkPlayer, "process_hint", lambda self: None)
    monkeypatch.setattr(LavalinkPlayer, "set_command_log", lambda self, *args, **kwargs: None)
    for module in (player_module, playback_steps):
        monkeypatch.setattr(module, "time", lambda: here.now)
    world.bot.loop = NS(create_task=lambda job: asyncio.get_running_loop().create_task(job))
    world.player = world.bot.music.players[world.gid] = player
    player.node = here.node(world)
    here.track = tune("m", url=URL)
    here.track.id, here.track.source_name = "codificada", "youtube"
    return here


async def started(here, start_position=0):
    """A próxima música, pela etapa real; o nó avisa que ela começou."""
    world = here.worlds[0]
    sent = world.player.node.update_player.await_count
    request = NS(
        track=here.track,
        encoded_track=None,
        force_np=False,
        inter=None,
        start_position=start_position,
        start_paused=False,
    )
    await playback_steps._pn_start(world.player, request)
    if world.player.node.update_player.await_count > sent:
        await here.event(world, wavelink.TrackStart, track=here.track)


@pytest.mark.asyncio
async def test_a_song_sent_from_the_beginning_counts(live):
    await started(live)
    await live.finish(live.worlds[0], 200)

    assert live.total() == 1


@pytest.mark.asyncio
async def test_a_song_that_only_ran_on_the_timer_does_not_count(live, monkeypatch):
    world = live.worlds[0]
    world.player.auto_pause = True

    async def wait(seconds):
        live.now += seconds

    monkeypatch.setattr(player_playback.asyncio, "sleep", wait)
    ended = AsyncMock()
    monkeypatch.setattr(event_steps, "_he_track_end", ended)
    await started(live)
    while not ended.await_count:
        await asyncio.wait({task for task in asyncio.all_tasks() if task is not asyncio.current_task()})
    await live.saved()

    assert live.now >= 200 and world.player.sent_from is None
    world.player.node.update_player.assert_not_awaited()
    assert live.docs() == []


async def moved_to_another_node(here, world):
    old, new = world.player.node, here.node(world, "outro")
    new.players = {}
    old._client = NS(get_node=lambda name: new)
    await world.player.change_node("outro")


async def back_from_saving_resources(here, world):
    await here.event(world, wavelink.TrackEnd, track=here.track, reason="STOPPED")
    await playback_steps._pn_start(
        world.player,
        NS(
            track=here.track,
            encoded_track=None,
            force_np=False,
            inter=None,
            start_position=world.player.position,
            start_paused=False,
        ),
    )


async def resumed_after_a_restart(here, world):
    position = world.player.position
    here.counts.forget_all()
    cog = NS(voice_check=AsyncMock())
    world.player.connect = AsyncMock()
    await PlayerSession.update_player(cog, world.player, world.channel, False, position, has_members=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("again", [moved_to_another_node, back_from_saving_resources, resumed_after_a_restart])
async def test_a_song_sent_again_from_the_middle_does_not_start_a_new_count(live, again):
    world = live.worlds[0]
    live.private(world, True)
    await started(live)
    live.now += 60
    live.private(world, False)
    await again(live, world)
    await live.event(world, wavelink.TrackStart, track=live.track)
    await live.finish(world, 140)

    assert live.docs() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("heard", "counted"), [(90, 0), (200, 1)])
async def test_a_session_resumed_paused_at_the_start_counts_only_what_is_heard_after_the_pause(live, heard, counted):
    world = live.worlds[0]
    world.player.current = live.track
    world.player.connect = AsyncMock()
    await PlayerSession.update_player(
        NS(voice_check=AsyncMock()), world.player, world.channel, True, 0, has_members=True
    )
    await live.event(world, wavelink.TrackStart, track=live.track)
    live.now += 500
    await world.player.set_pause(False)
    await live.finish(world, heard)

    assert live.total() == counted


@pytest.mark.asyncio
async def test_the_silence_while_there_is_no_node_is_not_listening(live):
    world = live.worlds[0]
    await started(live)
    live.now += 5
    world.player.node.is_available = False
    await live.fire("on_wavelink_node_connection_closed", world.player.node)
    live.now += 120
    await moved_to_another_node(live, world)
    await live.event(world, wavelink.TrackStart, track=live.track)
    await live.saved()

    assert live.docs() == []


@pytest.mark.asyncio
async def test_the_pause_and_the_end_of_the_player_reach_the_count(live, monkeypatch):
    world = live.worlds[0]
    monkeypatch.setattr(LavalinkPlayer, "process_destroy", AsyncMock())
    await started(live)
    await world.player.set_pause(True)
    live.now += 500
    await world.player.destroy()
    await live.saved()
    assert live.docs() == []

    await started(live)
    live.now += 100
    await world.player.destroy()
    await live.saved()
    assert live.total() == 1 and live.counts._playing == {}


@pytest.mark.asyncio
async def test_a_failure_of_the_count_never_reaches_the_player(live, monkeypatch, caplog):
    world, counts = live.worlds[0], live.counts
    broken = Mock(side_effect=RuntimeError(f"{URL} servidor 1"))
    closing, begun, ended = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(LavalinkPlayer, "process_destroy", closing)
    monkeypatch.setattr(event_steps, "_he_track_start", begun)
    monkeypatch.setattr(event_steps, "_he_track_end", ended)

    with monkeypatch.context() as patch:
        patch.setattr("empiremuse.utils.track_counts.countable", broken)
        await started(live)
    assert begun.await_count == 1 and counts._playing == {}

    await started(live)
    with monkeypatch.context() as patch:
        patch.setattr("empiremuse.utils.track_counts._Heard.set_paused", broken)
        await world.player.set_pause(True)
    assert world.player.paused and counts._playing == {}  # sem saber quanto tocou, não conta

    monkeypatch.setattr(counts, "_turn_day", broken)
    await started(live)
    await live.finish(world, 200)
    assert ended.await_count == 1
    await started(live)
    live.now += 200
    await world.player.destroy()
    await world.player.closing
    assert closing.await_count == 1

    assert broken.call_count == 4 and live.docs() == []
    assert URL not in caplog.text and "servidor 1" not in caplog.text


def test_old_counts_leave_at_midnight_with_the_count_off_and_nothing_playing(tmp_path):
    async def scene():
        loop = asyncio.get_running_loop()
        database = LocalDatabase(str(tmp_path / "db"))
        table = database._connect["global"]["track_counts"]
        table.insert_one({"_id": "2026-11-17:x", "day": "2026-11-17", "n": 1})
        counts = TrackCounts(NS(database=database), enabled=False, wall_clock=lambda: NOON + loop.time())
        counts.start(loop)
        left = []
        for _ in range(2):
            await asyncio.sleep(DAY / 2 + 10)
            left.append(len(list(table.find())))
            if len(left) == 1:
                table.insert_one({"_id": "2026-11-18:x", "day": "2026-11-18", "n": 1})
        await asyncio.sleep(DAY / 2)
        left.append(len(list(table.find())))
        await counts.aclose()
        return left

    assert simulated_run(scene()) == [0, 1, 0]
