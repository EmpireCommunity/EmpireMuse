"""O DJ aprova as músicas dos outros (``queue_approval``): o pedido espera na memória, por qualquer porta, e só o DJ de verdade o aceita."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import disnake
import pytest

from empiremuse import wavelink
from empiremuse.cogs.music import Music
from empiremuse.music_cog import jukebox_steps, radio_guard
from empiremuse.player import bring, effects
from empiremuse.player import call as player_call
from empiremuse.player.requests import MAX_PER_PERSON, MAX_PER_PLAYER, REQUEST_TTL_S
from empiremuse.player.results import Actor, Done
from empiremuse.player.snapshot import me_section, read_scene
from empiremuse.player.call import resolve_call
from empiremuse.utils.music import request_ui
from empiremuse.utils.music.models import LavalinkPlayer, playback_steps, player_state
from empiremuse.utils.music.errors import GenericError
from empiremuse.utils.radio.jukebox_errors import DJ_ONLY
from empiremuse.utils.radio.jukebox_errors import Refused as RadioRefused
from empiremuse.utils.user_ban import UserBans
from tests.cogs.test_jukebox_radio_mode import OTHER as OTHER_STATION
from tests.cogs.test_jukebox_radio_mode import member
from tests.cogs.test_jukebox_station import ROCK, make_world, station_player
from tests.player.test_player_enqueue import ASKED_IN_RADIO, DOORS, confirmed_radio, new
from tests.player.test_player_queue_ops import ME, NOT_DJ, OTHER, queue_of, queue_world
from tests.player.test_player_radio import UUID, by_button, by_service, empty_call, radio_world
from tests.player.test_player_radio import ME as RADIO_ME
from tests.player.test_player_service import kind
from tests.support.live_world import LiveWorld, join_pools, tune
from tests.support.player_world import World, song

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

DJ, THIRD = OTHER, Actor(3, guild_id=1)
GONE = "refused:not_found"


def approving(world):
    """Liga a aprovação no servidor; a pessoa 2 tem o cargo DJ e o prazo só passa quando o teste manda."""
    world.bot.get_data.return_value = {**world.bot.get_data.return_value, "queue_approval": True}
    world.expire = asyncio.Event()

    async def sleep(_):
        await world.expire.wait()

    world.service.sleep = sleep
    return world


def call(people=3, **kw):
    kw.setdefault("queue", [song("a", 1), song("b", 2)])
    return approving(World(people=people, dj_role={2}, **kw))


def pending(world):
    return [(request.user_id, "".join(t.unique_id for t in request.tracks)) for request in world.player.requests.items]


async def ask(world, *uids, actor=ME):
    result = await world.do.enqueue(actor, [song(uid, actor.user_id) for uid in uids or ("x",)])
    assert isinstance(result, Done) and result.fields["placed"] == "request" and result.fields["added"] == 0
    return result.fields["request"]["id"]


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.fixture
def answers(monkeypatch):
    """As respostas "pedido enviado" das portas."""
    said = []

    async def send(_, payload):
        said.append(payload)

    monkeypatch.setattr(radio_guard, "_send", send)
    monkeypatch.setattr(Music, "_play_answer", staticmethod(lambda req: lambda **kw: send(None, kw)))
    return said


# ---------------------------------------------------------------------- cada porta


@pytest.mark.parametrize("door", list(DOORS))
async def test_every_door_leaves_the_request_waiting_for_the_dj(door, answers):
    world = call()
    before = (queue_of(world), world.player.queue.version, world.player.current.unique_id)
    await DOORS[door][0](world)
    assert pending(world) == [(1, "x")]
    assert (queue_of(world), world.player.queue.version, world.player.current.unique_id) == before
    assert (
        world.player.dj == set() and not world.player.logs
    )  # quem só pediu não vira DJ, e o player não diz que entrou
    assert len(answers) == 1 and "Música x" in answers[0]["content"] and len(answers[0]["components"]) == 1


@pytest.mark.parametrize("current", ["atual", None], ids=["song", "no_song"])
@pytest.mark.parametrize("door", list(ASKED_IN_RADIO))
async def test_a_request_that_waits_never_stops_the_radio_nor_asks_about_it(monkeypatch, door, current, answers):
    world = call(current=current, queue=[])
    left = confirmed_radio(world, monkeypatch)
    await ASKED_IN_RADIO[door](world)
    assert left == [] and world.player.radio_mode is not None and pending(world) == [(1, "x")]
    radio_guard._ask.assert_not_awaited()


@pytest.mark.parametrize("who", ["real_dj", "named", "creator", "self_promoted", "requester", "nobody"])
async def test_only_a_real_dj_skips_the_approval_and_approves(who):
    world = approving(queue_world(who))
    world.join(4)
    theirs = await ask(world, "y", actor=Actor(4, guild_id=1))
    result = await world.do.enqueue(ME, new())
    decided = kind(await world.do.request_decide(ME, theirs, True))
    if who in ("real_dj", "named"):
        assert result.fields["placed"] == "queue" and decided == "done" and queue_of(world) == "abcdxy"
    else:
        assert result.fields["placed"] == "request" and decided == NOT_DJ and queue_of(world) == "abcd"


async def test_restricted_mode_asks_the_dj_and_replace_is_still_refused():
    world = call(restrict_mode=True)
    assert (await world.do.enqueue(ME, new())).fields["placed"] == "request" and len(pending(world)) == 1
    world = call()
    replace = await world.do.enqueue(ME, new(), replace=True, expected_queue=world.player.queue.version)
    assert kind(replace) == NOT_DJ and pending(world) == []


# ---------------------------------------------------------------------- aceitar, recusar, retirar


async def test_an_accepted_request_enters_at_the_end_and_belongs_to_who_asked():
    world = call()
    request = await ask(world, "x", "y")
    result = await world.do.request_decide(DJ, request, True)
    assert (result.fields["added"], result.fields["skipped"]) == (2, 0) and queue_of(world) == "abxy"
    assert {track.requester for track in list(world.player.queue)[2:]} == {1} and world.player.dj == set()
    assert result.queue_version == world.player.queue.version and pending(world) == []


async def test_two_approvals_at_once_add_the_song_once():
    world = call()
    world.player.named_dj |= {3}
    request = await ask(world)
    results = await asyncio.gather(*(world.do.request_decide(actor, request, True) for actor in (DJ, THIRD)))
    assert sorted(map(kind, results)) == ["done", GONE] and queue_of(world) == "abx"


async def test_with_nothing_playing_an_accepted_request_starts(monkeypatch):
    monkeypatch.setattr("empiremuse.player.effects.playback_steps.go_idle", AsyncMock())
    world = call(current=None, queue=[])
    request = await ask(world)
    assert world.player.current is None
    result = await world.do.request_decide(DJ, request, True)
    assert result.track_id == world.player.current.unique_id == "x"


async def test_who_asked_only_takes_back_their_own_request():
    world = call()
    request = await ask(world)
    assert kind(await world.do.request_decide(THIRD, request, False)) == GONE  # nem fica sabendo que existe
    assert kind(await world.do.request_decide(ME, request, True)) == NOT_DJ
    assert pending(world) == [(1, "x")]
    assert kind(await world.do.request_decide(ME, request, False)) == "done" and pending(world) == []
    assert queue_of(world) == "ab"


async def test_the_id_of_another_call_is_not_found():
    here, there = approving(LiveWorld((1, 2), dj_role={2})), approving(LiveWorld((3, 4), guild_id=2, dj_role={4}))
    join_pools(here, there)
    theirs = (await here.service.enqueue(Actor(3), [tune("x", 3)])).fields["request"]["id"]
    assert kind(await here.service.request_decide(Actor(2), theirs, True)) == GONE
    assert kind(await here.service.request_decide(Actor(4), theirs, True)) == "done"


async def test_a_dj_who_lost_the_role_cannot_accept_anymore():
    world = call()
    request = await ask(world)
    world.people[2].roles = []
    assert kind(await world.do.request_decide(DJ, request, True)) == NOT_DJ and queue_of(world) == "ab"


async def test_the_request_of_who_left_hides_until_they_come_back():
    world = call()
    request = await ask(world)
    world.leave(1)
    assert await world.do.requests_for_dj(DJ) == ()
    assert kind(await world.do.request_decide(DJ, request, True)) == GONE and queue_of(world) == "ab"
    world.join(1)
    assert kind(await world.do.request_decide(DJ, request, True)) == "done"


async def test_a_banned_person_is_never_accepted():
    world = call()
    request = await ask(world)
    bans = UserBans.__new__(UserBans)
    bans.is_blocked = lambda user_id: user_id == 1
    world.pool.user_bans = bans
    assert kind(await world.do.request_decide(DJ, request, True)) == GONE and queue_of(world) == "ab"


async def test_a_song_that_entered_by_another_way_keeps_its_place():
    world = call()
    request = await ask(world)
    await world.do.enqueue(DJ, new("x", "z"))
    result = await world.do.request_decide(DJ, request, True)
    assert result.fields["added"] == 0 and queue_of(world) == "abxz" and pending(world) == []


@pytest.mark.parametrize(
    ("block", "answer"),
    [
        (lambda w: w.bot.config.update(QUEUE_MAX_ENTRIES=2), "refused:queue_full"),
        (lambda w: setattr(w.player, "radio_mode", object()), "refused:radio_active:live"),
    ],
    ids=["queue_full", "live_radio"],
)
async def test_what_cannot_enter_now_keeps_waiting(block, answer):
    world = call()
    request = await ask(world)
    block(world)
    assert kind(await world.do.request_decide(DJ, request, True)) == answer and pending(world) == [(1, "x")]


async def test_turning_the_option_off_leaves_the_requests_to_decide():
    world = call()
    request = await ask(world)
    world.bot.get_data.return_value["queue_approval"] = False
    assert (await world.do.enqueue(ME, new("y"))).fields["placed"] == "queue"
    assert kind(await world.do.request_decide(DJ, request, True)) == "done" and queue_of(world) == "abyx"


# ---------------------------------------------------------------------- limites e prazo


async def test_the_limits_per_person_and_per_player():
    world = call(people=9)
    for n in range(MAX_PER_PERSON):
        await ask(world, f"m{n}")
    world.now += 60
    full = await world.do.enqueue(ME, new("mais"))
    assert kind(full) == "refused:queue_full:own_requests" and full.fields["limit"] == MAX_PER_PERSON
    for n in range(MAX_PER_PLAYER - MAX_PER_PERSON):
        await ask(world, f"p{n}", actor=Actor(3 + n // MAX_PER_PERSON, guild_id=1))
    full = await world.do.enqueue(Actor(9, guild_id=1), new("mais"))
    assert kind(full) == "refused:queue_full:requests" and len(world.player.requests.items) == MAX_PER_PLAYER


def found(uid, identifier, requester=1):
    """A mesma música, achada de novo: outro id, a mesma fonte e o mesmo ``identifier``."""
    track = song(uid, requester)
    track.identifier = identifier
    return track


@pytest.mark.regression
async def test_the_same_song_is_not_asked_twice_by_the_same_person():
    world = call()
    await world.do.enqueue(ME, [found("x1", "mesma")])
    again = await world.do.enqueue(ME, [found("x2", "mesma")])
    assert kind(again) == "refused:unchanged:already_requested" and pending(world) == [(1, "x1")]
    more = await world.do.enqueue(ME, [found("x3", "mesma"), found("y", "outra")])
    assert more.fields["skipped"] == 1 and pending(world) == [(1, "x1"), (1, "y")]
    # o pedido de outra pessoa não muda a resposta desta
    theirs = await world.do.enqueue(THIRD, [found("x4", "mesma", 3)])
    assert theirs.fields["placed"] == "request" and pending(world)[-1] == (3, "x4")


@pytest.mark.parametrize("uid", ["a", "atual"], ids=["queued", "playing"])
async def test_what_plays_or_is_in_the_queue_is_not_asked_again(uid):
    world = call()
    queued = await world.do.enqueue(THIRD, new(uid))
    assert (queued.fields["placed"], queued.fields["added"]) == ("queue", 0) and pending(world) == []


@pytest.mark.regression
async def test_the_requests_of_a_player_keep_no_more_songs_than_the_queue_takes():
    world = call(people=4)
    world.bot.config["QUEUE_MAX_ENTRIES"] = 5
    await ask(world, "p", "q", "r")
    cut = await world.do.enqueue(THIRD, new("s", "t", "u"))
    assert (cut.fields["placed"], cut.fields["skipped"]) == ("request", 1)
    full = await world.do.enqueue(Actor(4, guild_id=1), new("v"))
    assert kind(full) == "refused:queue_full" and full.fields["limit"] == 5
    assert pending(world) == [(1, "pqr"), (3, "st")]


@pytest.mark.regression
async def test_who_left_the_call_does_not_hold_the_full_list():
    world = call(people=9)
    for n in range(MAX_PER_PLAYER):
        await ask(world, f"p{n}", actor=Actor(3 + n // MAX_PER_PERSON, guild_id=1))
    assert kind(await world.do.enqueue(ME, new("x"))) == "refused:queue_full:requests"
    world.leave(4)
    await ask(world, "x")
    assert len(pending(world)) == MAX_PER_PLAYER and pending(world)[-1] == (1, "x")
    assert [uid for user, uid in pending(world) if user == 4] == ["p4", "p5"]  # saiu só o mais antigo


@pytest.mark.regression
async def test_a_song_that_plays_again_while_it_waits_does_not_enter_twice():
    world = call()
    request = await ask(world, "x", "y")
    world.player.current = world.player.requests.items[0].tracks[0]
    result = await world.do.request_decide(DJ, request, True)
    assert (result.fields["added"], result.fields["skipped"]) == (1, 0) and queue_of(world) == "aby"


async def test_a_request_ends_after_its_time():
    world, changes = call(), []
    request = await ask(world)
    await settle()
    world.service.add_change_listener(lambda: changes.append(1))
    world.now += REQUEST_TTL_S
    assert kind(await world.do.request_decide(DJ, request, True)) == GONE  # também antes de a tarefa acordar
    world.expire.set()
    await settle()
    assert pending(world) == [] and changes and world.player.requests.task.done()


@pytest.mark.parametrize("ends", ["expires", "is_erased"])
async def test_a_request_that_ends_during_the_approval_is_not_accepted(monkeypatch, ends):
    world = call()
    request = await ask(world)
    admit = world.service._admit

    async def ends_now(ctx):
        world.now += REQUEST_TTL_S if ends == "expires" else 0
        if ends == "is_erased":
            world.service.forget_user(1)
        return await admit(ctx)

    monkeypatch.setattr(world.service, "_admit", ends_now)
    assert kind(await world.do.request_decide(DJ, request, True)) == GONE and queue_of(world) == "ab"


@pytest.mark.regression
async def test_a_request_being_made_during_the_erase_does_not_stay(monkeypatch):
    world, admit = call(), None
    admit = world.service._admit

    async def erased_now(ctx):
        world.service.forget_user(1)
        return await admit(ctx)

    monkeypatch.setattr(world.service, "_admit", erased_now)
    assert kind(await world.do.enqueue(ME, new())) == GONE and pending(world) == []


async def test_erasing_the_data_of_a_person_drops_their_requests():
    world = call()
    await ask(world)
    await ask(world, "y", actor=THIRD)
    world.service.forget_user(1)
    assert pending(world) == [(3, "y")]


# ---------------------------------------------------------------------- sem player na call


async def test_a_request_brings_the_bot_and_the_idle_time_runs(monkeypatch):
    world = call()
    world.without_player()
    idle = AsyncMock()
    monkeypatch.setattr("empiremuse.player.effects.playback_steps.go_idle", idle)
    await ask(world)
    assert world.player.done == [("connect", 50)] and pending(world) == [(1, "x")]
    idle.assert_awaited_once_with(world.player)


async def test_a_request_whose_bot_cannot_join_does_not_stay(monkeypatch):
    world = call()
    world.without_player()
    monkeypatch.setattr(bring, "join", AsyncMock(side_effect=GenericError("sem permissão")))
    monkeypatch.setattr("empiremuse.player.enqueue.join", bring.join)
    assert kind(await world.do.enqueue(ME, new())) == "refused:bot_unavailable:join_failed"
    await settle()
    assert world.created[0].requests.items == () and world.bot.music.players == {}


@pytest.fixture
def idle(monkeypatch):
    began = AsyncMock()
    monkeypatch.setattr("empiremuse.player.effects.playback_steps.go_idle", began)
    return began


@pytest.mark.regression
async def test_a_bot_brought_by_a_request_whose_answer_failed_gets_its_idle_time(idle):
    world = call()
    world.without_player()
    with pytest.raises(RuntimeError):
        await world.do.enqueue(ME, new(), announce=AsyncMock(side_effect=RuntimeError("mensagem apagada")))
    assert pending(world) == [(1, "x")] and world.player.done == [("connect", 50)]
    idle.assert_awaited_once_with(world.player)


async def test_a_new_request_does_not_restart_the_idle_time(idle):
    world = call(current=None, queue=[], idle_task=object())
    await ask(world)
    idle.assert_not_awaited()


async def test_a_refused_request_does_not_take_the_player_where_another_waits(idle):
    world = call(current=None, queue=[])
    preparing = world.service.preparing
    preparing.mark(world.player, "recusado", made=True)
    await ask(world)
    await preparing.finish("recusado", refused=True)
    assert world.bot.music.players == {1: world.player} and pending(world) == [(1, "x")]


def real_idle(world):
    """O ``go_idle`` e o ``stop`` de verdade, com um nó que só responde quando o teste manda; começar uma música cancela o tempo ocioso."""
    player, answered = world.player, asyncio.Event()

    async def update_player(*_, **__):
        await answered.wait()

    async def process_next(inter=None, force_np=False, start_paused=False):
        if player.idle_task is not None:
            player.idle_task.cancel()
        player.idle_task, player.track_load_task = None, NS(done=lambda: True)
        player.current = player.queue.popleft() if player.queue else None

    player.node, player.stop = NS(version=4, update_player=update_player), lambda: wavelink.Player.stop(player)
    player.process_next, player.idling_mode, player.idle_task = process_next, asyncio.Event().wait, None
    world.bot.config["IDLE_TIMEOUT"], world.bot.loop = 180, asyncio.get_running_loop()
    return answered


@pytest.mark.regression
async def test_a_song_accepted_while_the_bot_goes_idle_is_not_ended_by_the_idle_time():
    world = call(current=None, queue=[])
    answered = real_idle(world)
    asked = asyncio.ensure_future(world.do.enqueue(ME, new()))
    await settle()
    await world.do.request_decide(DJ, world.player.requests.items[0].id, True)
    answered.set()
    await asked
    assert world.player.current.unique_id == "x" and world.player.idle_task is None


@pytest.mark.regression
@pytest.mark.parametrize("starts", [True, False], ids=["starts", "waits_in_the_queue"])
async def test_a_song_that_enters_while_the_last_one_stops_plays(starts):
    world = call(queue=[])
    answered, player = real_idle(world), world.player
    idle = asyncio.ensure_future(playback_steps.go_idle(player))
    await settle()
    player.queue.append(song("x"))
    if starts:
        await player.process_next()
    answered.set()
    await idle
    assert player.current is not None and player.current.unique_id == "x" and player.idle_task is None


@pytest.mark.regression
async def test_a_song_that_enters_while_the_autoplay_finds_nothing_plays():
    """Nada toca e a busca segura o player (``locked``): o ``process_next`` de quem pôs a música na fila não a começou."""
    world = call(current=None, queue=[])
    real_idle(world)
    player = world.player
    player.queue.append(song("x"))
    await playback_steps.go_idle(player)
    assert player.current is not None and player.current.unique_id == "x" and player.idle_task is None


@pytest.mark.regression
async def test_the_idle_time_does_not_begin_over_a_song_that_loads(idle):
    world = call(current=None, queue=[], locked=True)
    await effects.rest(world.player)
    idle.assert_not_awaited()
    world.player.locked = False
    await effects.rest(world.player)
    idle.assert_awaited_once_with(world.player)


@pytest.mark.regression
async def test_an_accepted_song_does_not_wait_for_a_bot_that_cannot_come_back(monkeypatch, idle):
    world = call(current=None, queue=[])
    world.player.played.append(heard := song("x", 2))
    request = await ask(world)
    begin = world.service._begin

    async def the_bot_drops(*args):
        assert queue_of(world) == "x"
        world.guild.me.voice = world.player.channel_id = None
        return await begin(*args)

    monkeypatch.setattr(world.service, "_begin", the_bot_drops)
    monkeypatch.setattr("empiremuse.player.enqueue.join", AsyncMock(side_effect=ConnectionError))
    result = await world.do.request_decide(DJ, request, True)
    assert kind(result) == "refused:bot_unavailable:join_failed" and not world.player.queue
    assert list(world.player.played) == [heard]


# ---------------------------------------------------------------------- a tela ao vivo


def me_of(world, uid):
    scene = read_scene(resolve_call(world.pool, uid), world.bot.get_data.return_value)
    return me_section(scene, world.people[uid], others_in_queue=True)


async def test_the_dj_sees_every_request_and_the_others_only_their_own():
    world = approving(LiveWorld((1, 2, 3), dj_role={2}))
    world.service.wall = lambda: world.wall_ms / 1000
    await world.service.enqueue(ME, [tune("x", 1), tune("y", 1)])
    seen = {uid: me_of(world, uid) for uid in (1, 2, 3)}
    assert {uid: me["can"]["add"] for uid, me in seen.items()} == {1: "ask", 2: "queue", 3: "ask"}
    assert seen[1]["requests"] == seen[2]["requests"] and seen[3]["requests"] == []
    (request,) = seen[2]["requests"]
    assert request["total"] == 2 and request["track"]["requester"]["id"] == "1" and request["track"]["has_cover"]
    assert request["expires_ms"] == world.wall_ms + REQUEST_TTL_S * 1000


async def test_with_the_option_off_the_screen_gets_what_it_got_before():
    world = LiveWorld((1, 2))
    me = me_of(world, 1)
    assert "requests" not in me and me["can"]["add"] == "queue"


# ---------------------------------------------------------------------- o aviso no Discord


def with_chat(world):
    message = NS(edit=AsyncMock(), delete=AsyncMock(), channel=NS(id=60))
    world.player.text_channel = NS(id=60, send=AsyncMock(return_value=message))
    return message, world.player.text_channel.send


def click_of(world, uid, action, request_id="", values=()):
    inter = world.inter(uid)
    inter.data = NS(custom_id=request_ui.custom_id(action, world.bot.user.id, request_id), values=list(values))
    inter.edit_original_message, inter.followup = AsyncMock(), NS(send=AsyncMock())
    return inter


async def press(world, uid, action, request_id="", values=()):
    """O clique e o que a pessoa lê depois dele."""
    inter = click_of(world, uid, action, request_id, values)
    cog = world.cog(Music)
    cog.bot.dispatch = world.bot.dispatch
    await cog._pending_request_click(inter)
    world.bot.dispatch.assert_not_called()
    return inter


async def test_three_requests_make_one_notice_without_names_or_songs():
    world = call()
    message, send = with_chat(world)
    first = await ask(world, "x")
    await settle()
    for uid in "yz":
        await ask(world, uid)
        await settle()
    send.assert_awaited_once()
    text = str(send.await_args.kwargs["content"])
    assert not any(word in text for word in ("Música", "<@")) and len(send.await_args.kwargs["components"]) == 1
    message.delete.assert_not_awaited()
    for request in (first, *(request.id for request in world.player.requests.items[1:])):
        await world.do.request_decide(DJ, request, False)
    await settle()
    message.delete.assert_awaited_once()


@pytest.mark.regression
async def test_a_new_notice_warns_the_dj_again_but_not_before_the_gap_ends():
    world = call()
    _, send = with_chat(world)
    request = await ask(world)
    await settle()
    await world.do.request_decide(DJ, request, False)
    await settle()
    waited = []

    async def sleep(seconds):
        waited.append(seconds)
        await world.expire.wait()

    world.service.sleep = sleep
    world.now += request_ui.NOTICE_GAP_S - 10
    await ask(world, "y")
    await settle()
    send.assert_awaited_once()
    assert waited == [10] and pending(world) == [(1, "y")]
    world.now += 10
    world.expire.set()
    await settle()
    assert send.await_count == 2


@pytest.mark.regression
async def test_a_notice_that_was_not_sent_is_tried_again_after_the_gap():
    world, waited = call(), []
    _, send = with_chat(world)
    send.side_effect = [RuntimeError("x"), send.return_value]

    async def sleep(seconds):
        waited.append(seconds)
        await world.expire.wait()

    world.service.sleep = sleep
    await ask(world)
    await settle()
    send.assert_awaited_once()
    assert waited == [request_ui.NOTICE_GAP_S]
    world.expire = asyncio.Event()
    world.now += request_ui.NOTICE_GAP_S
    world.player.requests.changed.set()
    await settle()
    assert send.await_count == 2 and world.player.requests.notice is send.return_value


@pytest.mark.regression
async def test_a_notice_that_was_not_deleted_is_tried_again_and_never_gets_another_beside_it():
    world = call()
    message, send = with_chat(world)
    message.delete.side_effect = [RuntimeError("x"), RuntimeError("x"), None]
    book = world.player.requests

    async def ask_and_take_back(uid):
        request = await ask(world, uid)
        await settle()
        await world.do.request_decide(ME, request, False)
        await settle()

    await ask_and_take_back("x")
    world.now += request_ui.NOTICE_GAP_S  # um aviso novo já poderia sair
    await ask_and_take_back("y")
    assert book.notice is message and not book.task.done()
    send.assert_awaited_once()
    world.now += request_ui.DELETE_RETRY_S
    world.expire.set()
    await settle()
    assert message.delete.await_count == 3 and book.notice is None and book.task.done()


@pytest.mark.regression
async def test_an_answer_that_was_not_deleted_is_tried_again_after_the_wait_and_then_given_up():
    """A resposta do pedido no canal fixo, sem aviso nenhum no meio: só ela espera ``DELETE_RETRY_S`` entre uma tentativa e outra."""
    answer, now = NS(delete=AsyncMock(side_effect=RuntimeError("x"))), 100.0
    book = call().player.requests
    book.answers["r1"] = answer

    for tries in range(1, request_ui.DELETE_TRIES):
        assert await request_ui.clear_messages(book, now) == request_ui.DELETE_RETRY_S
        assert await request_ui.clear_messages(book, now + 10) == request_ui.DELETE_RETRY_S - 10
        assert answer.delete.await_count == tries and "r1" in book.answers
        now += request_ui.DELETE_RETRY_S
    assert await request_ui.clear_messages(book, now) is None
    assert answer.delete.await_count == request_ui.DELETE_TRIES and not book.answers


@pytest.mark.regression
async def test_a_message_that_can_never_be_deleted_is_given_up():
    world = call()
    message, _ = with_chat(world)
    message.delete.side_effect = RuntimeError("x")

    async def sleep(seconds):
        world.now += seconds

    request = await ask(world)
    await settle()
    world.service.sleep = sleep
    await world.do.request_decide(ME, request, False)
    await settle()
    await settle()
    assert message.delete.await_count == request_ui.DELETE_TRIES and world.player.requests.task.done()


@pytest.mark.regression
async def test_the_time_discord_takes_counts_for_the_end_of_a_request():
    world, waited = call(), []
    _, send = with_chat(world)

    async def slow(**_):
        world.now += 30
        return NS(delete=AsyncMock())

    async def sleep(seconds):
        waited.append(seconds)
        await world.expire.wait()

    send.side_effect, world.service.sleep = slow, sleep
    await ask(world)
    await settle()
    assert waited == [REQUEST_TTL_S - 30]


@pytest.mark.regression
@pytest.mark.parametrize("place", ["channel", "thread", "forum_post"])
async def test_the_cleanup_of_the_channel_keeps_the_notice(place):
    world = call()
    notice, _ = with_chat(world)
    await ask(world)
    await settle()
    notice.id, player, left = 7, world.player, []
    other = NS(requests=NS(notice=NS(id=9)))  # outro bot do pool toca no mesmo servidor, com o aviso dele
    world.pool.get_all_bots = lambda: [world.bot, NS(music=NS(players={1: other}))]
    chat = [
        NS(id=uid, pinned=place == "thread", is_system=lambda: False, type=None, channel=NS(id=60)) for uid in (7, 8, 9)
    ]

    async def purge(*, check):
        left.extend(message.id for message in chat if not check(message))

    if place != "channel":
        player.text_channel = Mock(spec=disnake.Thread, id=60, owner_id=player.bot.user.id, message_count=2)
        player.text_channel.parent = Mock(spec=disnake.ForumChannel) if place == "forum_post" else None
    player.text_channel.purge, player.last_message_id, player.message = purge, None, None
    await LavalinkPlayer.channel_cleanup(player)
    assert left == [7, 9]


async def test_the_wait_for_the_end_of_a_request_ends_with_the_request():
    world, waits = call(), []

    async def sleep(_):
        waits.append(asyncio.current_task())
        await world.expire.wait()

    world.service.sleep = sleep
    request = await ask(world)
    await settle()
    await world.do.request_decide(DJ, request, False)
    await settle()
    assert len(waits) == 1 and waits[0].cancelled()


async def test_a_bot_that_enters_and_fails_after_with_only_a_request_plays_nothing(monkeypatch, idle):
    world = call(current=None, queue=[])
    world.guild.me.voice = world.player.channel_id = None

    async def enters_and_fails(*_):
        world.guild.me.voice, world.player.channel_id = NS(channel=world.channel), 50
        raise ConnectionError

    monkeypatch.setattr("empiremuse.player.enqueue.join_voice", enters_and_fails)
    with pytest.raises(ConnectionError):
        await world.do.enqueue(ME, [song("x", 1)])
    assert pending(world) == [(1, "x")] and "next" not in world.player.done


@pytest.mark.regression
async def test_a_request_during_the_end_of_the_bot_leaves_no_task_behind():
    world = call()
    message, _ = with_chat(world)
    await ask(world)
    await settle()
    await world.service.aclose()
    await ask(world, "y")
    assert not world.service._tasks
    world.service.close_requests(world.player)
    await settle()
    message.delete.assert_awaited_once()


@pytest.mark.regression
async def test_a_request_interrupted_while_the_bot_joins_was_never_made(monkeypatch):
    world, wrote = call(), []
    world.guild.me.voice = world.player.channel_id = None
    monkeypatch.setattr("empiremuse.player.enqueue.join", Mock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await world.service.enqueue(ME, [song("x", 1)], on_write=wrote.append)
    assert wrote == [True, False] and pending(world) == []


@pytest.mark.regression
async def test_a_request_accepted_while_the_bot_joins_still_counts_as_written(monkeypatch):
    world, wrote = call(current=None, queue=[]), []
    world.guild.me.voice = world.player.channel_id = None

    async def appears_and_falls(*_):
        world.guild.me.voice = NS(channel=world.channel)
        world.player.channel_id = 50
        assert kind(await world.do.request_decide(DJ, world.player.requests.items[0].id, True)) == "done"
        world.guild.me.voice = world.player.channel_id = None
        raise ConnectionError

    monkeypatch.setattr("empiremuse.player.enqueue.join_voice", appears_and_falls)
    await world.service.enqueue(ME, [song("x", 1)], on_write=wrote.append)
    assert wrote == [True] and world.player.current.unique_id == "x"


@pytest.mark.regression
@pytest.mark.parametrize("accepted", [False, True])
async def test_the_screen_is_told_when_a_failed_join_takes_the_request_back(monkeypatch, idle, accepted):
    world, seen = call(current=None, queue=[]), []
    monkeypatch.setattr("empiremuse.player.enqueue.join_voice", AsyncMock(side_effect=ConnectionError))
    request = await ask(world) if accepted else None
    world.service.add_change_listener(lambda: seen.append((len(pending(world)), queue_of(world))))
    if accepted:
        world.player.channel_id = None
        begin = world.service._begin

        async def the_bot_drops(*args):
            world.guild.me.voice = None
            return await begin(*args)

        monkeypatch.setattr(world.service, "_begin", the_bot_drops)
        result = await world.do.request_decide(DJ, request, True)
    else:
        world.guild.me.voice = world.player.channel_id = None
        result = await world.do.enqueue(ME, [song("x", 1)])
    assert kind(result) == "refused:bot_unavailable:join_failed"
    assert seen == [(0, "x") if accepted else (1, ""), (0, "")]


async def test_the_notice_goes_away_with_the_player(monkeypatch):
    world = call()
    message, _ = with_chat(world)
    await ask(world)
    await settle()
    monkeypatch.setattr(
        player_state, "_cu_cancel_tasks", Mock(side_effect=InterruptedError)
    )  # o resto do fim não é daqui
    with pytest.raises(InterruptedError):
        await LavalinkPlayer.cleanup(world.player)
    await settle()
    message.delete.assert_awaited_once()
    assert pending(world) == [] and world.player.requests.task.done()


@pytest.mark.parametrize("failure", [disnake.Forbidden(NS(status=403, reason="x"), "x"), RuntimeError("x")])
async def test_a_notice_that_fails_never_loses_the_request(failure):
    world = call()
    world.player.text_channel = NS(id=60, send=AsyncMock(side_effect=failure))
    request = await ask(world)
    await settle()
    assert kind(await world.do.request_decide(DJ, request, True)) == "done"


@pytest.mark.parametrize("action", ["list", "pick", "yes", "no"])
async def test_the_list_and_its_buttons_are_only_for_the_dj(action):
    world = call()
    request = await ask(world)
    inter = await press(world, 3, action, request, [request])
    answer = inter.edit_original_message.await_args.kwargs
    assert "Música x" not in str(answer) and not answer["components"] and not answer["embeds"]
    assert pending(world) == [(1, "x")] and queue_of(world) == "ab"
    if action == "list":  # o aviso é público: a resposta é outra mensagem, só de quem clicou
        inter.response.defer.assert_awaited_once_with(ephemeral=True, with_message=True)


async def test_the_dj_picks_and_accepts_in_the_list():
    world = call()
    request = await ask(world)
    listed = (await press(world, 2, "list")).edit_original_message.await_args.kwargs
    assert "Música x" in listed["embeds"][0].description and len(listed["components"]) == 1
    picked = (await press(world, 2, "pick", values=[request])).edit_original_message.await_args.kwargs
    assert [button.custom_id.split(":")[3] for button in picked["components"][1].children] == ["yes", "no"]
    done = (await press(world, 2, "yes", request)).edit_original_message.await_args.kwargs
    assert "Música x" in done["content"] and done["components"] == [] and queue_of(world) == "abx"


async def test_taking_back_changes_the_answer_only_for_who_may():
    """A resposta do ``/play`` é pública: o clique de outra pessoa não a muda."""
    world = call()
    request = await ask(world)
    stranger = await press(world, 3, "drop", request)
    stranger.edit_original_message.assert_not_awaited()
    assert stranger.followup.send.await_args.kwargs["ephemeral"] is True and pending(world) == [(1, "x")]
    mine = await press(world, 1, "drop", request)
    assert mine.edit_original_message.await_args.kwargs["components"] == [] and pending(world) == []


@pytest.mark.regression
async def test_taking_back_an_answer_already_deleted_is_not_an_error():
    world = call()
    request = await ask(world)
    inter = click_of(world, 1, "drop", request)
    inter.edit_original_message.side_effect = disnake.NotFound(NS(status=404, reason="x"), "x")
    cog = world.cog(Music)
    cog.bot.dispatch = Mock()
    await cog._pending_request_click(inter)
    cog.bot.dispatch.assert_not_called()
    assert pending(world) == []


@pytest.mark.regression
@pytest.mark.parametrize("cleanup", [True, False])
async def test_the_answer_in_the_jukebox_channel_goes_with_the_request_only_with_the_cleanup(monkeypatch, cleanup):
    world, sent = call(), NS(delete=AsyncMock())
    monkeypatch.setattr(radio_guard, "_send", AsyncMock(return_value=sent))
    message = NS(id=5, author=world.people[1], guild=world.guild, channel=world.channel)
    req = NS(
        message=message, player=world.player, tracks=new(), radio_pass=radio_guard.RadioPass(None), cleanup=cleanup
    )
    req.data, req.embed = {"check_other_bots_in_vc": False}, None
    monkeypatch.setattr(jukebox_steps, "_pr_name_file", lambda req: None)
    await jukebox_steps._pr_enqueue(world.cog(Music), req)
    await settle()
    sent.delete.assert_not_awaited()
    await world.do.request_decide(DJ, world.player.requests.items[0].id, True)
    await settle()
    assert sent.delete.await_count == cleanup


@pytest.mark.regression
async def test_the_step_of_the_radio_does_not_say_that_a_sent_request_was_cancelled(monkeypatch, answers):
    """A aprovação foi ligada com o passo aberto: a pessoa confirmou parar a rádio, mas o pedido espera o DJ e ela segue."""
    world = call(current=None, queue=[], radio_mode=object())
    closed = AsyncMock()
    monkeypatch.setattr(radio_guard, "_close", closed)
    passed = radio_guard.RadioPass(world.player.radio_epoch, NS())
    inter = world.inter(1)
    accepted = await radio_guard.enqueue_songs(
        world.service, ME, inter, world.player, passed, new(), announce=AsyncMock()
    )
    text = closed.await_args.args[1]
    assert not accepted and pending(world) == [(1, "x")] and world.player.radio_mode is not None
    assert text == world.player.tr("jukebox.radio.leave.waits_dj") and len(answers) == 1


@pytest.mark.parametrize("raw", ["muse:req:v1:", "muse:req:v1:yes:x:1", "muse:req:v2:yes:1:x", "musicplayer_skip"])
async def test_an_id_that_is_not_ours_is_ignored(raw):
    assert request_ui.parse_click(raw) is None


async def test_the_list_with_every_request_fits_the_discord_limits():
    world = call(people=9)
    for n in range(MAX_PER_PLAYER):
        track = song(f"p{n}", 1)
        track.title = "*_[]" * 60
        await world.do.enqueue(Actor(3 + n // MAX_PER_PERSON, guild_id=1), [track])
    payload = request_ui.list_payload(world.player.tr, world.player.requests.items, 900)
    assert len(payload["embeds"][0].description) <= 4096
    options = payload["components"][0].children[0].options
    assert len(options) == MAX_PER_PLAYER and all(0 < len(option.label) <= 100 for option in options)


# ---------------------------------------------------------------------- rádio ao vivo e estação

REFUSED = "refused:forbidden:not_dj"


def radio_approval(world, on=True):
    world.bot.get_data.return_value = {**world.bot.get_data.return_value, "queue_approval": on}


@pytest.mark.parametrize("ask_radio", [by_button, by_service])
@pytest.mark.parametrize("scene", ["idle", "song", "radio"])
@pytest.mark.parametrize("who", ["creator", "self_promoted", "nobody", "named", "staff"])
async def test_a_live_radio_is_only_for_the_dj(monkeypatch, who, scene, ask_radio):
    world, player = radio_world(monkeypatch, who=who, current="música" if scene == "song" else None)
    if scene == "radio":
        world.members[10].guild_permissions.administrator = True
        assert await by_service(world, OTHER_STATION) == "done"
        world.members[10].guild_permissions.administrator = who == "staff"
        world.clock.t += 60
    radio_approval(world)
    before = (player.current, player.radio_mode)
    answer = await ask_radio(world)
    if who == "named" and scene == "radio":
        assert answer == "vote"  # de rádio para rádio quem decide é a porta de sempre
        await world.radio.vote_click(world.inter(world.members[11]), player.radio_vote.nonce)
        assert player.radio_mode.uuid == UUID
    elif who in ("named", "staff"):
        assert answer == "done" and player.radio_mode.uuid == UUID
    else:
        assert answer == REFUSED and (player.current, player.radio_mode) == before and player.radio_vote is None


@pytest.mark.parametrize("current", [None, "música"], ids=["idle", "song"])
@pytest.mark.parametrize("creator", [10, 99], ids=["creator", "nobody"])
async def test_a_station_is_only_for_the_dj(monkeypatch, creator, current):
    world = make_world(monkeypatch)
    radio_approval(world)
    player = station_player(world, creator=creator, current=current)
    with pytest.raises(RadioRefused) as refused:
        await world.radio.request_station(world.inter(world.members[10]), ROCK)
    assert refused.value.key == DJ_ONLY
    assert player.station is None and player.radio_vote is None and player.current == current
    world.members[10].guild_permissions.administrator = True
    await world.radio.request_station(world.inter(world.members[10]), ROCK)
    assert player.station.ref == ROCK


@pytest.mark.parametrize("target", ["live", "station"])
async def test_a_vote_open_when_the_option_goes_on_starts_nothing(monkeypatch, target):
    if target == "live":
        world, player = radio_world(monkeypatch)
        player.station = None
        assert await by_service(world) == "vote"
    else:
        world = make_world(monkeypatch)
        for uid in (11, 12):
            world.add(member(uid, world.channel))
        player = station_player(world, current="música", queue=[song("a", 11)], creator=99)
        await world.radio.request_station(world.inter(world.members[10]), ROCK)
    radio_approval(world)
    await world.radio.vote_click(world.inter(world.members[11]), player.radio_vote.nonce)
    await settle()
    assert player.radio_mode is None and player.station is None and player.current == "música"
    assert player.radio_vote is None


@pytest.mark.regression
@pytest.mark.parametrize("step", ["create", "ask", "vote"])
@pytest.mark.parametrize("target", ["live", "station"])
async def test_a_settings_read_that_hangs_refuses_the_radio_and_frees_the_player(monkeypatch, target, step):
    world = make_world(monkeypatch)
    for uid in (11, 12):
        world.add(member(uid, world.channel))
    player = station_player(world, current="música", queue=[song("a", 11)], creator=99)
    choose, ref = (world.radio.request_live, UUID) if target == "live" else (world.radio.request_station, ROCK)
    if step == "create":
        world.bot.music.players.clear()
        world.guild.me.voice, world.radio._create_player = None, AsyncMock()
    if step == "vote":
        await choose(world.inter(world.members[10]), ref)

    async def hangs(*_, **__):
        await asyncio.Event().wait()

    world.bot.get_data = hangs
    monkeypatch.setattr(player_call, "GUILD_DATA_DEADLINE_S", 0)
    if step == "vote":
        going = asyncio.ensure_future(world.radio.vote_click(world.inter(world.members[11]), player.radio_vote.nonce))
    else:
        going = asyncio.ensure_future(choose(world.inter(world.members[10]), ref))
    await settle()
    assert going.done() and not player.radio_lock.locked()
    if step == "vote":
        going.result()
    else:
        assert going.exception().key == "player.control.bot_unavailable"
    assert player.radio_mode is None and player.station is None and player.current == "música"
    assert player.radio_vote is None


@pytest.mark.regression
async def test_named_dj_can_reconnect_the_radio_with_approval_on(monkeypatch):
    world, play = empty_call(monkeypatch)
    radio, _ = radio_world(monkeypatch)
    world.pool.radio.jukebox.check_dj = radio.radio.check_dj
    world.guild_data["queue_approval"] = True
    player = world.bot.music.players[1] = world.player
    player.channel_id = None
    player.named_dj.add(ME.user_id)

    assert kind(await world.service.radio_play(ME, UUID)) == "done"
    assert world.created == [] and player.done == [("connect", world.channel.id)]
    play.assert_awaited_once_with(world.people[ME.user_id], player, UUID)


async def test_a_radio_refused_by_the_service_does_not_bring_the_bot(monkeypatch):
    world, play = empty_call(monkeypatch)
    world.pool.radio.jukebox.check_dj = AsyncMock(side_effect=RadioRefused(DJ_ONLY))
    assert kind(await world.service.radio_play(ME, UUID)) == REFUSED
    assert world.created == [] and play.await_count == 0


@pytest.mark.parametrize("target", ["live", "station"])
async def test_a_refused_radio_does_not_bring_the_bot(monkeypatch, target):
    world = make_world(monkeypatch)
    radio_approval(world)
    world.guild.me.voice, world.radio._create_player = None, AsyncMock()
    ask_for = world.radio.request_live if target == "live" else world.radio.request_station
    with pytest.raises(RadioRefused) as refused:
        await ask_for(world.inter(world.members[10]), UUID if target == "live" else ROCK)
    assert refused.value.key == DJ_ONLY
    world.radio._create_player.assert_not_awaited()


async def test_leaving_the_radio_still_follows_the_vote(monkeypatch):
    world, player = radio_world(monkeypatch, current=None)
    assert await by_service(world) == "done"
    radio_approval(world)
    assert kind(await world.pool.player_control.radio_leave(RADIO_ME)) == "vote" and player.radio_mode is not None
