"""A contagem das mais tocadas pelos eventos de verdade do player e do Discord: privada em qualquer momento não conta, um servidor soma no
máximo 1 por música e dia, a escondida não volta, e nada diz quem, onde nem a que horas (PT-35, PT-36)."""

import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from empiremuse import wavelink
from empiremuse.i18n import get_i18n
from empiremuse.utils import track_counts as counts_module
from empiremuse.utils.hardreset import hard_reset
from empiremuse.utils.music.models import event_steps
from empiremuse.utils.track_blocklist import TrackBlocklist
from empiremuse.utils.track_counts import CountsUnavailable, Hidden, TrackCounts, hidden_target
from tests.support.counts_stage import DAY, NOON, URL, stages, video
from tests.support.live_world import tune

pytestmark = [pytest.mark.critical, pytest.mark.asyncio]


@pytest.fixture
def stage(tmp_path, monkeypatch):
    yield from stages(tmp_path, monkeypatch)


async def test_a_song_asked_in_a_public_call_counts_with_only_the_song_and_the_day(stage):
    world = stage()
    await world.play()

    [doc] = world.docs()
    assert doc == {
        "_id": f"2026-12-21:{hidden_target(URL).key}",
        "day": "2026-12-21",
        "source": "youtube",
        "title": "Música m",
        "author": "Artista",
        "duration_ms": 200_000,
        "url": URL,
        "cover_url": "https://i.example.com/c.jpg",
        "n": 1,
    }


async def test_off_by_default_nothing_is_counted(stage):
    world = stage(enabled=False)
    await world.play()

    assert world.docs() == []


async def turns_private_at_the_end(stage, world):
    stage.private(world, True)


async def bot_out_of_the_call(stage, world):
    world.guild.me.voice = None


async def shard_down(stage, world):
    world.gateway = False


async def guild_unavailable(stage, world):
    world.guild.unavailable = True


async def everyone_left(stage, world):
    for uid in (1, 2, 3):
        world.leave(uid)
    world.join(77).bot = True


async def everyone_deafened(stage, world):
    for uid in (1, 2, 3):
        world.join(uid, deaf=True)


async def bot_muted(stage, world):
    world.guild.me.voice.mute = True


async def bot_suppressed(stage, world):
    world.guild.me.voice.suppress = True


async def node_out(stage, world):
    world.player.node.is_available = False


async def saving_resources(stage, world):
    world.player.auto_pause = True


@pytest.mark.parametrize(
    "change",
    [
        turns_private_at_the_end,
        bot_out_of_the_call,
        shard_down,
        guild_unavailable,
        everyone_left,
        everyone_deafened,
        bot_muted,
        bot_suppressed,
        node_out,
        saving_resources,
    ],
)
async def test_private_unheard_or_unknown_at_the_start_or_at_the_end_does_not_count(stage, change):
    at_the_end, at_the_start = stage(), stage()
    await at_the_end.play(middle=lambda world: change(at_the_end, world))
    await change(at_the_start, at_the_start.worlds[0])
    await at_the_start.play()

    assert at_the_end.docs() == at_the_start.docs() == []


@pytest.mark.parametrize("unheard", [everyone_left, everyone_deafened])
async def test_a_song_that_starts_unheard_does_not_count_even_if_someone_joins(stage, unheard):
    world = stage()

    async def someone_comes(server):
        await world.fire("on_voice_state_update", server.join(1), NS(channel=None), NS(channel=server.channel))

    await unheard(world, world.worlds[0])
    await world.play(middle=someone_comes)

    assert world.total() == 0


async def closed_and_opened(stage, world):
    """Os dois eventos chegam juntos: quando o primeiro é visto, a call já voltou a ser pública."""
    before = NS(id=world.channel.id, overwrites={"everyone": "fechada"})
    await stage.fire("on_guild_channel_update", before, world.channel)


async def everyone_lost_the_view(stage, world):
    before, after = (NS(permissions=p, guild=world.guild, is_default=lambda: True) for p in (0, 1))
    await stage.fire("on_guild_role_update", before, after)


async def moved_and_back(stage, world):
    member = NS(id=world.bot.user.id, guild=world.guild)
    await stage.fire("on_voice_state_update", member, NS(channel=NS(id=9)), NS(channel=world.channel))


async def shard_dropped(stage, world):
    await stage.fire("on_shard_disconnect", 0)


async def nobody_heard_for_a_moment(stage, world):
    for change in (everyone_left, everyone_deafened):
        await change(stage, world)
        await stage.fire("on_voice_state_update", NS(id=1, guild=world.guild), NS(channel=world.channel), NS())
        for uid in (1, 2, 3):
            world.join(uid)


async def bot_muted_for_a_moment(stage, world):
    voice = world.guild.me.voice
    voice.mute = True
    await stage.fire("on_voice_state_update", NS(id=world.bot.user.id, guild=world.guild), voice, voice)
    voice.mute = False


async def bot_muted_and_back_before_the_event(stage, world):
    """Quando o evento é visto, o cache já mostra o bot desmutado: só ``after`` diz que ele ficou mudo."""
    member, call = NS(id=world.bot.user.id, guild=world.guild), world.channel
    await stage.fire("on_voice_state_update", member, NS(channel=call, mute=False), NS(channel=call, mute=True))


async def the_only_listener_left_and_came_back_before_the_event(stage, world):
    for uid in (2, 3):
        world.leave(uid)
    await stage.fire("on_voice_state_update", NS(id=1, guild=world.guild), NS(channel=world.channel), NS(channel=None))


async def node_dropped(stage, world):
    """O fim da faixa não chega: o nó volta e a faixa recomeça de onde parou."""
    await stage.fire("on_wavelink_node_connection_closed", world.player.node)


async def guild_dropped(stage, world):
    await stage.fire("on_guild_unavailable", world.guild)


@pytest.mark.parametrize(
    "change",
    [
        closed_and_opened,
        everyone_lost_the_view,
        moved_and_back,
        shard_dropped,
        guild_dropped,
        nobody_heard_for_a_moment,
        bot_muted_for_a_moment,
        bot_muted_and_back_before_the_event,
        the_only_listener_left_and_came_back_before_the_event,
        node_dropped,
    ],
)
async def test_a_change_in_the_middle_does_not_count_even_if_the_call_is_public_again(stage, change):
    world = stage()
    await world.play(middle=lambda server: change(world, server))

    assert world.docs() == []


async def renamed(stage, world):
    await stage.fire("on_guild_channel_update", NS(id=world.channel.id, overwrites={}), world.channel)


async def other_channel(stage, world):
    after = NS(id=999, guild=world.guild, overwrites={})
    await stage.fire("on_guild_channel_update", NS(id=999, overwrites={"everyone": 1}), after)


async def someone_joined(stage, world):
    await stage.fire("on_voice_state_update", world.join(4), NS(channel=None), NS(channel=world.channel))


async def two_of_three_stopped_listening(stage, world):
    world.leave(1)
    await stage.fire("on_voice_state_update", NS(id=1, guild=world.guild), NS(channel=world.channel), NS(channel=None))
    await stage.fire(
        "on_voice_state_update", world.join(2, deaf=True), NS(channel=world.channel), world.people[2].voice
    )


@pytest.mark.parametrize("change", [renamed, other_channel, someone_joined, two_of_three_stopped_listening])
async def test_what_does_not_change_the_call_still_counts(stage, change):
    world = stage()
    await world.play(middle=lambda server: change(world, server))

    assert world.total() == 1


@pytest.mark.parametrize(
    "song",
    [
        {"autoplay": True},
        {"requester": 901},  # o próprio bot: autoplay e rádio
        {"requester": 0},
        {"stream": True},
        {"url": "https://cdn.example.com/a.mp3"},
        {"url": "https://soundcloud.com/artista/musica/s-AbC123"},
        {"url": "https://soundcloud.com/artista/musica?secret_token=s-AbC123"},
    ],
)
async def test_autoplay_live_direct_and_secret_songs_do_not_count(stage, song):
    world = stage()
    await world.play(seconds=300, **song)

    assert world.docs() == []


@pytest.mark.parametrize("mode", ["radio_id", "radio_mode", "radio_custom"])
async def test_a_radio_does_not_count(stage, mode):
    world = stage()
    server = world.worlds[0]
    setattr(server.player, mode, True)
    world.counts.playback_started(server.bot, server.player, tune("m", url=URL))

    assert world.counts._playing == {}


async def test_the_pause_does_not_count_as_heard(stage):
    world = stage()

    async def paused(server):
        world.counts.playback_paused(server.bot, server.player, True)
        world.now += 500
        world.counts.playback_paused(server.bot, server.player, False)

    await world.play(seconds=90, middle=paused)
    assert world.docs() == []
    await world.play(seconds=100, middle=paused)
    assert world.total() == 1


async def test_one_server_adds_one_per_song_and_day_and_the_set_goes_at_midnight(stage):
    world = stage(servers=2)
    first, second = world.worlds
    for server in (first, first, second):
        await world.play(server)
    assert world.total() == 2 and len(world.docs()) == 1

    world.wall += DAY / 2 + 1
    world.counts._turn_day()  # o que o relógio marcado para a meia-noite chama
    assert world.counts._counted == set()
    await world.play(first)

    assert sorted((doc["day"], doc["n"]) for doc in world.docs()) == [("2026-12-21", 2), ("2026-12-22", 1)]


async def test_after_35_days_the_document_is_gone(stage):
    world = stage()
    world.fill(20, day="2026-12-21")
    for days, left in ((34, 1), (35, 0)):
        world.wall = NOON + days * DAY
        await world.counts._prune(datetime.fromtimestamp(world.wall, UTC).date().isoformat())
        assert len(world.docs()) == left


async def test_the_sum_of_the_days_leaves_out_the_first_ones_and_today(stage):
    world = stage()
    for day, n in (("06", 99), ("07", 7), ("13", 8), ("14", 99)):
        world.fill(n, day=f"2023-11-{day}")
    world.fill(0, 14, day="2023-11-08")
    window = {"first": "2023-11-07", "before": "2023-11-14", "at_least": 15}
    key = hidden_target(video(0)).key

    summed = await world.pool.database.sum_days(**window, db_name="track_counts", collection="global")
    assert summed == [{"_id": key, "n": 15, "newest": f"2023-11-13:{key}"}]


async def test_the_list_changes_once_a_day_and_the_plays_of_today_wait_for_tomorrow(stage):
    world = stage()
    world.fill(*[15] * 10, 14)
    before = await world.counts.top()
    world.fill(*[40] * 11, day="2026-12-21")
    world.fill(*[40] * 11, day="2026-12-13")  # fora da janela
    restarted = TrackCounts(world.pool, enabled=True, wall_clock=lambda: world.wall)

    assert len(before) == 10
    assert await world.counts.top() == await restarted.top() == before
    world.wall += DAY
    assert len(await world.counts.top()) == 11


async def test_the_order_is_read_once_a_day_and_a_failed_read_is_not_kept(stage, monkeypatch):
    world = stage()
    world.fill(*[15] * 10)
    reads, read = [], world.pool.database.sum_days

    async def seen(**kwargs):
        reads.append(kwargs)
        if len(reads) == 1:
            raise OSError
        return await read(**kwargs)

    monkeypatch.setattr(world.pool.database, "sum_days", seen)
    with pytest.raises(CountsUnavailable):
        await world.counts.top()
    for _ in range(3):
        assert len(await world.counts.top()) == 10
    assert len(reads) == 2


async def test_a_hardreset_during_the_read_leaves_nothing_of_the_old_list(stage, monkeypatch):
    world = stage()
    world.fill(*[15] * 10)
    read = world.pool.database.sum_days

    async def wiped_meanwhile(**kwargs):
        rows = await read(**kwargs)
        monkeypatch.undo()
        world.counts.forget_all()
        return rows

    monkeypatch.setattr(world.pool.database, "sum_days", wiped_meanwhile)
    assert await world.counts.top() == ()
    world.pool.database._connect["global"].drop_collection("track_counts")
    assert await world.counts.top() == ()


async def test_a_hardreset_while_the_indexes_are_created_makes_them_again(stage, monkeypatch):
    world = stage()
    created = AsyncMock(side_effect=lambda *args, **kwargs: created.await_count == 1 and world.counts.forget_all())
    monkeypatch.setattr(world.pool.database, "ensure_index", created)
    for n in range(3):
        await world.play(url=video(n))

    assert created.await_count == 2


async def test_the_indexes_are_created_again_after_a_hardreset(stage, monkeypatch):
    world = stage()
    created = AsyncMock()
    monkeypatch.setattr(world.pool.database, "ensure_index", created)
    monkeypatch.setattr(world.pool.database, "ensure_ttl_index", created)
    for _ in range(2):
        await world.play()
        await world.play(url=video(1))
        assert created.await_count == 2
        created.reset_mock()
        world.counts.forget_all()


async def heard_to_the_end(world):
    """Uma música ouvida inteira; a gravação fica rodando."""
    server = world.worlds[0]
    server.player.current = tune("m", url=URL, requester=1)
    await world.event(server, wavelink.TrackStart, track=server.player.current)
    world.now += 200
    await world.event(server, wavelink.TrackEnd, track=server.player.current, reason="FINISHED")


def ready_for_a_hardreset(world, tmp_path, monkeypatch):
    monkeypatch.setenv("EMPIREMUSE_HOME", str(tmp_path))
    world.pool.radio = NS(manager=NS(known_radios=lambda: [], stop_radios=AsyncMock()), forget_all=lambda: None)
    world.pool.similar_songs = world.pool.deezer_songs = NS(forget_all=lambda: None)
    world.pool.user_prefix_cache, world.pool.guild_prefix_cache = {}, {}


async def test_a_count_still_writing_when_the_hardreset_starts_leaves_nothing_after_it(stage, tmp_path, monkeypatch):
    world = stage()
    ready_for_a_hardreset(world, tmp_path, monkeypatch)
    gate, writing, add = asyncio.Event(), asyncio.Event(), world.pool.database.add_one

    async def slow(*args, **kwargs):  # já passou da conferência do ``hardreset``: está gravando
        writing.set()
        await gate.wait()
        return await add(*args, **kwargs)

    monkeypatch.setattr(world.pool.database, "add_one", slow)
    await heard_to_the_end(world)
    await writing.wait()
    reset = asyncio.ensure_future(hard_reset(world.pool, author_id=1))
    while not world.counts._holds and not reset.done():
        await asyncio.sleep(0)
    gate.set()
    await reset
    await world.saved()
    assert world.docs() == []

    await world.play()
    assert world.total() == 1


async def cancelled_while_draining(world, monkeypatch):
    gate, add = asyncio.Event(), world.pool.database.add_one

    async def slow(*args, **kwargs):
        await gate.wait()
        return await add(*args, **kwargs)

    monkeypatch.setattr(world.pool.database, "add_one", slow)
    await heard_to_the_end(world)
    reset = asyncio.ensure_future(hard_reset(world.pool, author_id=1))
    while not world.counts._holds and not reset.done():
        await asyncio.sleep(0)
    reset.cancel()
    await asyncio.gather(reset, return_exceptions=True)
    gate.set()
    await world.saved()


async def failed_forgetting_the_radios(world, monkeypatch):
    def broken():
        raise RuntimeError

    world.pool.radio.forget_all = broken
    with pytest.raises(RuntimeError):
        await hard_reset(world.pool, author_id=1)


@pytest.mark.parametrize("stopped", [cancelled_while_draining, failed_forgetting_the_radios])
async def test_a_hardreset_cancelled_or_failed_never_leaves_the_count_stopped(stage, tmp_path, monkeypatch, stopped):
    world = stage()
    ready_for_a_hardreset(world, tmp_path, monkeypatch)
    await stopped(world, monkeypatch)
    before = world.total()

    await world.play(url=video(1))
    assert world.total() == before + 1


async def test_two_hardresets_at_once_keep_the_count_stopped_until_both_end(stage, tmp_path, monkeypatch):
    world = stage()
    ready_for_a_hardreset(world, tmp_path, monkeypatch)
    both, gate, wipe, wipes = asyncio.Event(), asyncio.Event(), world.pool.database.wipe, []

    async def overlapping(*args, **kwargs):
        """O primeiro apaga só quando o segundo já segurou a contagem; o segundo espera o portão."""
        wipes.append(1)
        if len(wipes) == 1:
            await both.wait()
        else:
            both.set()
            await gate.wait()
        return await wipe(*args, **kwargs)

    monkeypatch.setattr(world.pool.database, "wipe", overlapping)
    first = asyncio.ensure_future(hard_reset(world.pool, author_id=1))
    second = asyncio.ensure_future(hard_reset(world.pool, author_id=1))
    await first
    await world.play()  # durante o apagamento do segundo
    counted_meanwhile = world.docs()
    gate.set()
    await second

    assert counted_meanwhile == []
    await world.play()
    assert world.total() == 1


async def test_the_close_cancels_the_writes_that_pass_the_wait(stage, monkeypatch):
    world = stage()
    monkeypatch.setattr(counts_module, "CLOSE_WAIT_S", 0)

    async def never(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(world.pool.database, "ensure_ttl_index", never)
    await heard_to_the_end(world)
    writing = set(world.counts._tasks)

    await world.counts.aclose()
    assert writing and all(task.done() for task in writing)


@pytest.mark.parametrize("failure", [wavelink.TrackException, wavelink.TrackStuck])
async def test_the_wait_to_recover_from_a_failure_is_not_heard(stage, monkeypatch, failure):
    world = stage()
    server = world.worlds[0]

    async def recovering(player, event):
        world.now += 10

    for name in ("_he_track_exception", "_he_track_stuck"):
        monkeypatch.setattr(event_steps, name, recovering)
    server.player.current = tune("m", url=URL, requester=1)
    await world.event(server, wavelink.TrackStart, track=server.player.current)
    world.now += 95
    await world.event(server, failure, track=server.player.current)
    await world.event(server, wavelink.TrackEnd, track=server.player.current, reason="LOAD_FAILED")
    await world.saved()

    assert world.docs() == []


async def test_a_hidden_song_leaves_at_once_and_stays_out_after_a_restart_and_a_hardreset(stage, tmp_path, monkeypatch):
    monkeypatch.setenv("EMPIREMUSE_HOME", str(tmp_path))
    world = stage()
    world.fill(*[20] * 11)
    target = hidden_target(video(3))
    assert len(await world.counts.top()) == 11

    await world.counts.hide(target)
    now = [song.item_id for song in await world.counts.top()]
    world.pool.radio = NS(manager=NS(known_radios=lambda: [], stop_radios=AsyncMock()), forget_all=lambda: None)
    world.pool.similar_songs = world.pool.deezer_songs = NS(forget_all=lambda: None)
    world.pool.user_prefix_cache, world.pool.guild_prefix_cache = {}, {}
    await hard_reset(world.pool, author_id=1)
    wiped = world.docs()
    world.fill(*[20] * 11)
    restarted = TrackCounts(world.pool, enabled=True, clock=lambda: 0.0, wall_clock=lambda: NOON)

    assert target.key not in now and len(now) == 10
    assert wiped == [] and await world.counts.hidden() == [target]
    assert target.key not in [song.item_id for song in await restarted.top()]
    assert await restarted.show(target.key) and not await restarted.show(target.key)
    assert len(await restarted.top()) == 11


async def test_a_hardreset_keeps_the_songs_blocked_by_the_owner(stage, tmp_path, monkeypatch):
    world = stage()
    ready_for_a_hardreset(world, tmp_path, monkeypatch)
    await TrackBlocklist(world.pool).add("youtube:x", "", "copyright")

    await hard_reset(world.pool, author_id=1)

    after = TrackBlocklist(world.pool)
    await after.boot()
    assert [record.key for record in after.listed()] == ["youtube:x"]


async def test_without_the_hidden_list_there_is_no_list(stage, monkeypatch):
    world = stage()
    world.fill(*[20] * 11)
    query = world.pool.database.query_data

    async def broken(*args, db_name, **kwargs):
        if db_name == "track_hidden":
            raise OSError
        return await query(*args, db_name=db_name, **kwargs)

    monkeypatch.setattr(world.pool.database, "query_data", broken)
    with pytest.raises(CountsUnavailable):
        await world.counts.top()


async def test_the_log_never_says_the_song_the_server_or_the_count(stage, caplog, monkeypatch):
    world = stage()
    monkeypatch.setattr(world.pool.database, "add_one", AsyncMock(side_effect=OSError(f"{URL} Música m servidor 1")))
    with caplog.at_level(logging.DEBUG, logger="empiremuse.utils.track_counts"):
        await world.play()

    [record] = [each for each in caplog.records if each.name == "empiremuse.utils.track_counts"]
    assert record.getMessage() == "Mais tocadas: o banco falhou em add_one (OSError)"
    assert record.exc_info is None


async def test_the_owner_command_hides_and_shows_by_link_or_key(stage):
    world = stage()
    world.pool.i18n = get_i18n()
    ctx = NS(guild=None, send=AsyncMock())
    key = hidden_target(URL).key

    async def run(*args, **kwargs):
        await world.cog.most_played.callback(world.cog, ctx, *args, **kwargs)
        assert ctx.send.await_args.kwargs["allowed_mentions"].everyone is False
        return ctx.send.await_args.args[0]

    assert key in await run("esconder", target=f"<{URL}>")
    assert await world.counts.hidden() == [Hidden(key, URL)]
    assert key in await run()
    await run("hide", target="https://example.com/a.mp3")
    assert len(await world.counts.hidden()) == 1
    await run("mostrar", target=key)
    assert await world.counts.hidden() == []
