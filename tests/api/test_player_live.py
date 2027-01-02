"""O estado ao vivo do player por assinatura (``api/live``): quem recebe o quê, quando para de receber e quanto fica na memória."""

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import disnake
import pytest

from empiremuse.api import live
from empiremuse.api.live import LinkClosed
from empiremuse.player import call as player_call
from empiremuse.player import snapshot
from empiremuse.utils.user_ban import UserBans
from tests.api.test_openapi_contract import SpecChecker, load_spec
from tests.player.test_player_gateway import CALL, Pool, event, shard_guild
from tests.support.live_panel import OLD_KEY, Panel
from tests.support.live_world import LivePlayer, LiveWorld, join_pools, tune

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

MINUTE = 60


def gone(reason, refusal="not_in_voice"):
    """O ``detached`` com a prévia do "+": ``refusal=None``, pôr uma música na fila traria o bot."""
    return {
        "type": "detached",
        "reason": reason,
        "can_queue": refusal is None,
        "queue_refusal": refusal,
        "invite_url": None,
    }


async def watching(world=None, uid=1, **kw):
    """Uma pessoa com a aba aberta e o primeiro ``snapshot`` já recebido."""
    world = world or LiveWorld(**kw)
    panel = Panel(world.pool)
    sub = panel.open(panel.login(uid))
    await panel.tick()
    assert panel.kinds(sub) == ["snapshot"]
    return world, panel, sub


# ------------------------------------------------------------------ snapshot, patch e me


async def test_a_new_tab_gets_a_snapshot_and_then_only_what_changed():
    world, panel, sub = await watching(queue=[tune("b", 2)])
    await panel.tick()
    quiet = panel.kinds(sub)

    world.player.volume = 40
    await panel.tick()
    (patch,) = panel.got(sub)

    assert quiet == []
    assert set(patch) == {"type", "epoch", "seq", "server_ms", "modes"}
    assert (patch["type"], patch["seq"], patch["modes"]["volume"]) == ("patch", 2, 40)


async def test_the_snapshot_has_every_section_and_what_the_person_can_do():
    world = LiveWorld(queue=[tune("b", 2)])
    panel = Panel(world.pool)
    sub = panel.open(panel.login(1))
    await panel.tick()

    (message,) = panel.got(sub)

    sections = {"state", "call", "bot", "track", "clock", "queue", "vote", "radio", "modes", "me"}
    assert set(message) == {"type", "epoch", "seq", "server_ms"} | sections
    assert (message["seq"], message["state"], message["queue"]["total"]) == (1, "playing", 1)
    assert message["me"]["can"]["skip"] == "direct"


async def test_a_song_that_plays_on_sends_nothing_and_a_seek_sends_the_clock():
    world, panel, sub = await watching()
    for _ in range(20):
        await panel.tick()
    quiet = panel.kinds(sub)

    world.player.last_position, world.player.last_update = 90_000, int(panel.wall.now * 1000)
    await panel.tick()
    (patch,) = panel.got(sub)

    assert quiet == []
    assert patch["clock"]["position_ms"] == 91_000


async def test_the_clock_of_a_song_the_node_did_not_report_goes_out_once():
    """Até o primeiro relato do nó a posição é o começo da música: mandada uma vez, e de novo só se a pausa ou a velocidade muda. A mesma
    música que recomeça volta a tela para o começo, também uma vez."""
    world, panel, sub = await watching()
    player, sent = world.player, []

    async def seconds(count):
        for _ in range(count):
            await panel.tick()
        sent.append([m["clock"]["position_ms"] for m in panel.got(sub) if "clock" in m])

    player.last_position, player.last_update = 90_000, int(panel.wall.now * 1000)
    await seconds(1)
    player.last_position = player.last_update = 0
    await seconds(10)
    player.paused = True
    await seconds(5)
    player.paused, player.filters = False, {"timescale": {"speed": 1.5}}
    await seconds(5)
    player.last_position, player.last_update = 30_000, int(panel.wall.now * 1000)
    await seconds(5)

    assert sent == [[91_000], [0], [0], [0], [31_500]]


async def test_can_is_sent_again_when_the_queue_the_roles_or_the_named_djs_change():
    world, panel, sub = await watching()
    seen = []
    changes = (
        lambda: world.player.queue.append(tune("b", 2)),  # a fila passa a ter música de outra pessoa
        lambda: world.player.named_dj.add(1),
        lambda: world.player.named_dj.clear(),
        lambda: setattr(world.people[1], "roles", [NS(id=777)]),
    )
    for change in changes:
        change()
        await panel.tick()
        (me,) = [message for message in panel.got(sub) if message["type"] == "me"]
        seen.append((me["can"]["stop"], me["can"]["queue"]))

    assert seen == [("vote", False), ("direct", True), ("vote", False), ("direct", True)]


async def test_a_vote_reaches_everybody_as_a_count_and_only_the_voter_as_theirs():
    world = LiveWorld((1, 2, 3), requester=3)
    panel = Panel(world.pool)
    mine, other = panel.open(panel.login(1)), panel.open(panel.login(2))
    await panel.tick()
    panel.got(mine), panel.got(other)

    await world.do.skip(live_actor(1))
    await panel.tick()
    to_me, to_other = panel.got(mine), panel.got(other)

    assert [message["type"] for message in to_me] == ["patch", "me"]
    assert to_me[1]["voted"] == ["skip"]
    assert [message["type"] for message in to_other] == ["patch"]
    assert to_other[0]["vote"] == {"needed": 2, "skip": 1, "back": 0, "stop": 0}


def live_actor(uid):
    from empiremuse.player.results import Actor

    return Actor(uid, "panel")


async def test_resync_answers_with_a_snapshot_at_most_every_two_seconds():
    _, panel, sub = await watching()
    seen = []
    for _ in range(4):
        panel.say(type="resync", sub=sub)
        await panel.tick()
        seen.append(panel.kinds(sub))

    assert seen == [[], ["snapshot"], [], ["snapshot"]]


async def test_a_player_that_fails_does_not_stop_the_other_call(caplog):
    broken, fine = LiveWorld((1,), guild_id=1), LiveWorld((2,), guild_id=2)
    panel = Panel(join_pools(broken, fine))
    lost, sub = panel.open(panel.login(1)), panel.open(panel.login(2))
    del broken.player.volume

    await panel.tick()
    await panel.tick()

    assert (panel.kinds(lost), panel.kinds(sub)) == ([], ["snapshot"])
    assert len([record for record in caplog.records if record.name == live.logger.name]) == 1


# ------------------------------------------------------------------ cada aba só vê a call dela (PT-03)


async def test_two_calls_and_twenty_tabs_opening_and_closing_never_mix():
    worlds = {gid: LiveWorld(range(gid * 100, gid * 100 + 5), guild_id=gid) for gid in (1, 2)}
    panel = Panel(join_pools(*worlds.values()))
    tokens = {uid: panel.login(uid) for world in worlds.values() for uid in world.people}
    tabs: dict[str, int] = {}
    closed: set[str] = set()
    for step in range(60):
        uid = sorted(tokens)[(step * 7) % 10]
        if len(tabs) >= 20 or step % 3 == 2:
            old = next(iter(tabs))
            tabs.pop(old)
            panel.say(type="unsubscribe", sub=old)
            panel.got(old)
            closed.add(old)
        tabs[panel.open(tokens[uid])] = uid // 100
        for gid, world in worlds.items():
            world.player.volume = 10 + step
            world.player.queue.append(tune(f"g{gid}-{step}", gid * 100))
        await panel.tick()
        assert not closed & set(panel.inbox)
        for sub, gid in tabs.items():
            for message in panel.got(sub):
                if "call" in message:
                    assert message["call"]["guild"]["id"] == str(gid)
                items = message.get("queue", {}).get("items", [])
                assert all(item["id"].startswith(f"g{gid}-") for item in items)

    assert len(tabs) == 20


async def test_an_id_used_twice_gives_neither_tab_a_call():
    world = LiveWorld((1, 2))
    panel = Panel(world.pool)
    sub = panel.open(panel.login(1))
    await panel.tick()
    panel.got(sub)

    panel.open(panel.login(2), sub)
    world.player.volume = 30
    await panel.tick()
    await panel.tick()

    assert panel.got(sub) == [{"type": "detached", "reason": "session_ended"}]


async def test_an_id_does_not_open_again_after_the_tab_closed():
    world = LiveWorld((1, 2))
    panel = Panel(world.pool)
    sub = panel.open(panel.login(1))
    await panel.tick()
    panel.got(sub)
    panel.say(type="unsubscribe", sub=sub)

    panel.open(panel.login(2), sub)
    change_everything(world)
    await panel.tick()

    assert panel.got(sub) == [{"type": "detached", "reason": "session_ended"}]


async def test_the_connection_closes_at_the_limit_of_ids_and_never_takes_an_old_one(monkeypatch):
    monkeypatch.setattr(live, "MAX_USED_IDS", 2)
    _, panel, old = await watching()
    panel.say(type="unsubscribe", sub=old)
    panel.open(panel.login(2))
    await panel.tick()
    panel.open(panel.login(3))
    panel.open(panel.login(1), old)

    with pytest.raises(LinkClosed) as closed:
        await panel.tick()

    assert closed.value.code == live.CLOSE_TRY_AGAIN
    assert old not in panel.link.subs


async def test_one_person_cannot_spend_the_ids_of_the_connection(monkeypatch):
    monkeypatch.setattr(live, "MAX_IDS_PER_USER", 2)
    monkeypatch.setattr(live, "MAX_USED_IDS", 4)
    _, panel, first = await watching()
    token = panel.login(1)
    for _ in range(5):
        panel.say(type="unsubscribe", sub=first)
        first = panel.open(token)
    await panel.tick()

    other = panel.open(panel.login(2))
    await panel.tick()

    assert panel.got(first) == [{"type": "error", "code": "limit"}]
    assert panel.kinds(other) == ["snapshot"]  # a conexão segue, e os outros abrem

    panel.clock.now += live.USER_IDS_WINDOW_S
    again = panel.open(token)
    await panel.tick()

    assert panel.kinds(again) == ["snapshot"]


async def test_refused_subscribes_neither_spend_the_ids_nor_stop_the_link(monkeypatch):
    monkeypatch.setattr(live, "MAX_USED_IDS", 4)
    monkeypatch.setattr(live, "MAX_SUBSCRIPTIONS", 3)
    _, panel, first = await watching()
    refused = [panel.open("inventado") for _ in range(10)]
    other = panel.open(panel.login(2))

    await panel.tick()

    assert panel.kinds(other) == ["snapshot"]
    assert [len(panel.got(sub)) for sub in refused] == [1] * 10  # cada aba recusada recebe o seu aviso


@pytest.mark.regression
@pytest.mark.parametrize("anonymous", [False, True])
async def test_one_client_cannot_silence_another_tabs_refusal(monkeypatch, anonymous):
    monkeypatch.setattr(live, "MAX_SUBSCRIPTIONS", 8)
    monkeypatch.setattr(live, "MAX_PER_SESSION", 1)
    panel = Panel(LiveWorld().pool)
    first, other = panel.login(1), panel.login(2)
    panel.open(first)
    panel.open(other)
    sub = panel.open("inventado" if anonymous else first)
    for _ in range(10):
        panel.open("inventado" if anonymous else first, sub if anonymous else None)
    refused = panel.open("inventado" if anonymous else other)

    await panel.tick()

    assert panel.kinds(refused) == ["detached" if anonymous else "error"]


async def test_a_tab_closed_while_a_message_leaves_gets_nothing_more():
    world = LiveWorld((1, 2))
    panel = Panel(world.pool)
    first, second = panel.open(panel.login(1)), panel.open(panel.login(2))
    panel.before_send = lambda message: panel.say(type="unsubscribe", sub=second)

    await panel.tick()

    assert (panel.kinds(first), panel.kinds(second)) == (["snapshot"], [])


@pytest.mark.parametrize(("logins", "tabs", "accepted"), [(1, 4, 3), (2, 3, 5)])
async def test_limits_per_session_and_per_person(logins, tabs, accepted):
    world = LiveWorld()
    panel = Panel(world.pool)
    subs = [panel.open(token) for token in [panel.login(1) for _ in range(logins)] for _ in range(tabs)]

    await panel.tick()

    got = [panel.got(sub)[0] for sub in subs]
    assert [message["type"] for message in got].count("snapshot") == accepted
    assert {message["code"] for message in got if message["type"] == "error"} == {"limit"}


# ------------------------------------------------------------------ saiu da call ou o bot caiu (PT-04)


def change_everything(world):
    world.player.volume += 1
    world.player.queue.append(tune(f"n{len(world.player.queue)}", 2))


async def test_nothing_after_leaving_the_call_and_a_snapshot_on_return():
    world, panel, sub = await watching()
    world.leave(1)
    seen = []
    for _ in range(5):
        change_everything(world)
        await panel.tick()
        seen += panel.got(sub)
    world.join(1)
    await panel.tick()

    assert seen == [gone("left_call")]
    assert panel.kinds(sub) == ["snapshot"]


@pytest.mark.parametrize("kind", ["patch", "snapshot"])
async def test_the_call_is_checked_at_each_send_and_not_only_once_per_round(kind):
    first, second = LiveWorld((1,), guild_id=1), LiveWorld((2, 3), guild_id=2)
    panel = Panel(join_pools(first, second))
    subs = {uid: panel.open(panel.login(uid)) for uid in (1, 2, 3)}
    await panel.tick()
    for sub in subs.values():
        panel.got(sub)

    def leaves(_):  # sai enquanto o quadro da outra call é mandado, com a rodada já no meio
        if 2 in second.channel.voice_states:
            second.leave(2)

    panel.before_send = leaves
    for world in (first, second):
        if kind == "patch":
            change_everything(world)
    for sub in subs.values():
        if kind == "snapshot":
            panel.say(type="resync", sub=sub)
    await panel.tick(2)

    assert panel.got(subs[2]) == [gone("left_call")]
    assert kind in panel.kinds(subs[3])


async def test_the_gateway_down_detaches_everybody_until_it_returns():
    world, panel, sub = await watching()
    world.gateway = False
    seen = []
    for _ in range(3):
        change_everything(world)
        await panel.tick()
        seen += panel.got(sub)
    world.gateway = True
    await panel.tick()

    assert seen == [gone("bot_offline", "bot_unavailable")]
    assert panel.kinds(sub) == ["snapshot"]


async def test_a_real_bot_with_the_shard_down_sends_nothing_even_with_people_leaving():
    pool = Pool()
    bot = pool.add()
    bot._connection.user = NS(id=900, name="Muse", avatar=None)
    guild = pool.ready(bot, shard_guild(0), [1, 2])
    world = NS(bot=bot, guild=guild, channel=guild.get_channel(CALL), wall_ms=0)
    player = bot.music.players[guild.id] = LivePlayer(world, tune("a", 1), [], guild_id=guild.id)
    await event(bot, "shard_ready", 0)
    assert isinstance(bot, disnake.AutoShardedClient)
    assert bot.ws is None
    panel = Panel(pool)
    sub = panel.open(panel.login(1))
    await panel.tick()
    first = panel.kinds(sub)

    await event(bot, "shard_disconnect", 0)  # a pessoa sai, mas o cache não fica sabendo
    player.volume = 20
    await panel.tick()
    down = panel.got(sub)
    await event(bot, "shard_ready", 0)
    pool.ready(bot, shard_guild(0), [2])  # o servidor novo já vem sem ela
    await panel.tick()

    assert first == ["snapshot"]
    assert down == [gone("bot_offline", "bot_unavailable")]
    assert panel.got(sub) == [gone("left_call")]


@pytest.mark.parametrize("opened", ["before", "during"])
async def test_offline_becomes_left_call_when_the_gateway_is_back_without_the_person(opened):
    world = LiveWorld((1, 2))
    panel = Panel(world.pool)
    token = panel.login(1)
    if opened == "before":
        sub = panel.open(token)
        await panel.tick()
        panel.got(sub)
    world.gateway = False
    world.leave(1)
    if opened == "during":
        sub = panel.open(token)
    for _ in range(3):
        await panel.tick()
    offline = panel.got(sub)
    world.gateway = True
    for _ in range(3):
        await panel.tick()
    back = panel.got(sub)
    world.join(1)
    await panel.tick()

    assert offline == [gone("bot_offline", "bot_unavailable")]
    assert back == [gone("left_call")]
    assert panel.kinds(sub) == ["snapshot"]


async def test_moving_to_another_call_clears_the_first_and_shows_the_second():
    old, new = LiveWorld((1, 2), guild_id=1), LiveWorld((3,), guild_id=2)
    join_pools(old, new)
    _, panel, sub = await watching(old)
    old.leave(1)
    new.join(1)

    await panel.tick()

    cleared, shown = panel.got(sub)
    assert cleared == gone("moved", None)
    assert (shown["type"], shown["call"]["guild"]["id"]) == ("snapshot", "2")


async def test_two_calls_at_once_show_none():
    one, two = LiveWorld((1,), guild_id=1), LiveWorld((3,), guild_id=2)
    join_pools(one, two)
    _, panel, sub = await watching(one)
    two.join(1)  # um dos caches está velho: não dá para saber qual

    await panel.tick()

    assert panel.got(sub) == [gone("moved", "ambiguous_call")]


async def test_the_player_that_ends_detaches_once():
    world, panel, sub = await watching()
    await world.player.destroy()
    await panel.tick()
    await panel.tick()

    assert panel.got(sub) == [gone("no_player", "no_player")]


async def test_a_call_the_bot_may_not_enter_does_not_promise_the_bot():
    world = LiveWorld((1,))
    world.without_player()
    world.channel.permissions_for = lambda member: NS(connect=False, speak=True)
    panel = Panel(world.pool)
    sub = panel.open(panel.login(1))
    await panel.tick()

    assert panel.got(sub) == [gone("left_call", "no_voice_permission")]


@pytest.mark.parametrize("guild_id", [None, 1])
async def test_a_person_in_a_call_without_a_player_knows_that_a_song_brings_the_bot(guild_id):
    """O motivo não basta: no painel ele é ``left_call`` dentro e fora de uma call."""
    world = LiveWorld((1,))
    world.without_player()
    panel = Panel(world.pool)
    sub = panel.open(panel.login(1, guild_id=guild_id))
    await panel.tick()
    inside = panel.got(sub)
    world.leave(1)
    await panel.tick(3)
    outside = panel.got(sub)
    for _ in range(4):
        await panel.tick()
    quiet = panel.got(sub)
    world.join(1)
    await panel.tick(3)
    back = panel.got(sub)

    reason = "no_player" if guild_id else "left_call"
    assert inside == back == [gone(reason, None)]
    assert (outside, quiet) == ([gone("left_call")], [])


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda world: setattr(world.player, "is_closing", True), "no_player"),  # encerrando, ainda na lista do bot
        (lambda world: world.people.pop(1), "left_call"),  # na call, mas fora do cache de membros
    ],
)
async def test_a_call_that_can_no_longer_be_read_detaches_and_the_rounds_wait(change, reason):
    world, panel, sub = await watching()
    change(world)
    await panel.tick()
    panel.link.wake.clear()
    await panel.tick()

    assert panel.got(sub) == [gone(reason, "other_call" if reason == "left_call" else reason)]
    assert not panel.link.wake.is_set()


async def test_an_activity_session_only_sees_the_server_it_was_opened_in():
    here, there = LiveWorld((1,), guild_id=1), LiveWorld((3,), guild_id=2)
    panel = Panel(join_pools(here, there))
    right, wrong = panel.open(panel.login(1, guild_id=1)), panel.open(panel.login(1, guild_id=2))

    await panel.tick()

    assert panel.kinds(right) == ["snapshot"]
    assert [message["type"] for message in panel.got(wrong)] == ["detached"]


# ------------------------------------------------------------------ a sessão acabou (PT-15)


def ban(world, panel, token):
    bans = UserBans(world.pool)
    bans._records, bans._loaded = {1: object()}, True
    world.pool.user_bans = bans


ENDS = {
    "logout": lambda world, panel, token: panel.store.destroy_api(token),
    "erasure": lambda world, panel, token: panel.store.destroy_user("1"),
    "ban": ban,
    "hardreset": lambda world, panel, token: panel.store.forget_all(),
}


@pytest.mark.parametrize("cause", ENDS)
async def test_the_session_that_ended_closes_the_tab(cause):
    world = LiveWorld()
    panel = Panel(world.pool)
    token = panel.login(1)
    sub = panel.open(token)
    await panel.tick()
    panel.got(sub)

    ENDS[cause](world, panel, token)
    change_everything(world)
    await panel.tick()

    assert panel.got(sub) == [{"type": "detached", "reason": "session_ended"}]
    assert panel.link.subs == {}


@pytest.mark.parametrize("guild_id", [None, 1])
async def test_an_open_tab_does_not_renew_the_session(guild_id):
    world = LiveWorld()
    panel = Panel(world.pool)
    sub = panel.open(panel.login(1, guild_id=guild_id))
    seen = []
    for _ in range(61):
        panel.say(type="pong")
        await panel.tick(MINUTE - 1)
        seen += panel.kinds(sub)
        for id_hash, session in panel.activity.sessions():
            panel.activity.confirm(id_hash, session)
    panel.say(type="pong")
    await panel.tick(MINUTE - 1)

    assert "detached" not in seen
    assert panel.kinds(sub) == ["detached"]


async def test_the_previous_service_key_that_expires_closes_the_connection():
    world = LiveWorld()
    panel = Panel(world.pool, key=OLD_KEY)
    sub = panel.open(panel.login(1))
    await panel.tick()
    assert panel.kinds(sub) == ["snapshot"]

    with pytest.raises(LinkClosed) as closed:
        await panel.tick(30)

    assert closed.value.code == live.CLOSE_SESSION


async def test_a_token_that_is_not_valid_gets_no_call():
    world = LiveWorld()
    panel = Panel(world.pool)
    subs = [panel.open(token) for token in ("a" * 43, None, 7)]

    await panel.tick()

    assert [panel.got(sub) for sub in subs] == [[{"type": "detached", "reason": "session_ended"}]] * 3


@pytest.mark.parametrize("token", ["inventado", "", "\ud800", "ã" * 43, "a" * 129])
async def test_a_malformed_token_ends_only_its_own_tab(token):
    world, panel, sub = await watching()

    bad = panel.open(token)
    change_everything(world)
    await panel.tick()

    assert panel.got(bad) == [{"type": "detached", "reason": "session_ended"}]
    assert "patch" in panel.kinds(sub)


LINK_ENDS = {
    "key": lambda panel: setattr(panel.wall, "now", panel.wall.now + 30),
    "shutdown": lambda panel: setattr(panel.store, "_closing", True),
    "silence": lambda panel: setattr(panel.clock, "now", panel.clock.now + live.SILENCE_S),
}


@pytest.mark.parametrize("cause", LINK_ENDS)
async def test_what_ends_the_connection_is_checked_at_each_send(cause):
    world = LiveWorld((1, 2, 3))
    panel = Panel(world.pool, key=OLD_KEY)
    for uid in (1, 2, 3):
        panel.open(panel.login(uid))
    panel.before_send = lambda message: LINK_ENDS[cause](panel)

    with pytest.raises(LinkClosed):
        await panel.tick()

    assert len(panel.frames) == 1


async def test_a_connection_that_was_replaced_ends_even_with_a_send_waiting():
    _, panel, _ = await watching()
    links = live.LiveLinks()
    links.add(panel.link)
    panel.stuck = asyncio.Event()
    panel.say(type="ping")
    running = asyncio.ensure_future(panel.link.run())
    await panel.settle()
    assert len(panel.waiting) == 1

    for _ in range(live.MAX_LINKS):
        links.add(Panel(LiveWorld().pool).link)
    await panel.settle()

    assert isinstance(running.exception() if running.done() else None, LinkClosed)


async def test_silence_closes_and_ping_is_answered():
    _, panel, _ = await watching()
    panel.say(type="ping")
    await panel.tick(live.PING_EVERY_S)
    talk = [message["type"] for message in panel.frames if message["type"] in ("ping", "pong")]
    await panel.tick(34)
    with pytest.raises(LinkClosed):
        await panel.tick(1)

    assert talk == ["pong", "ping"]


@pytest.mark.parametrize("raw", ["{", "[]", "1", b"{}", "[" * 100_000])
async def test_a_message_that_is_not_an_object_closes_the_connection(raw):
    _, panel, _ = await watching()
    panel.link.receive(raw)

    with pytest.raises(LinkClosed) as closed:
        await panel.tick()

    assert closed.value.code == live.CLOSE_BAD_MESSAGE


# ------------------------------------------------------------------ a configuração do servidor, lida fora da rodada


async def hangs(*_, **__):
    await asyncio.Event().wait()


async def test_a_slow_settings_read_stops_no_other_call():
    slow, fine = LiveWorld((1,), guild_id=1), LiveWorld((2, 3), guild_id=2)
    slow.bot.get_data = hangs
    panel = Panel(join_pools(slow, fine))
    waiting, leaving, watcher = (panel.open(panel.login(uid)) for uid in (1, 2, 3))
    await panel.tick()
    first = [panel.kinds(sub) for sub in (waiting, leaving, watcher)]

    fine.leave(2)
    change_everything(fine)
    panel.say(type="ping")
    await panel.tick()

    assert first == [[], ["snapshot"], ["snapshot"]]
    assert panel.kinds(leaving) == ["detached"]
    assert "patch" in panel.kinds(watcher)
    assert {"type": "pong"} in panel.frames


@pytest.mark.parametrize("problem", ["error", "deadline"])
async def test_a_settings_read_that_fails_keeps_the_last_value_and_is_tried_again(problem, monkeypatch, caplog):
    world, panel, sub = await watching(queue=[tune("b", 2)])
    world.people[1].roles = [NS(id=777)]  # o cargo DJ da configuração
    await panel.tick()
    before, works = panel.got(sub)[-1]["can"], world.bot.get_data
    broken = AsyncMock(side_effect=RuntimeError("fora"))
    if problem == "deadline":
        monkeypatch.setattr(player_call, "GUILD_DATA_DEADLINE_S", 0)
        broken = AsyncMock(side_effect=hangs)
    world.bot.get_data = broken

    for _ in range(12):
        await panel.tick()
    kept = panel.kinds(sub)
    world.bot.get_data = works
    monkeypatch.undo()
    world.bot.get_data.return_value = {"djroles": []}
    await panel.tick(live.GUILD_DATA_S)
    await panel.tick()

    assert before["queue"] is True
    assert (kept, broken.await_count) == ([], 2)
    assert panel.got(sub)[-1]["can"]["queue"] is False
    assert len([record for record in caplog.records if record.name == live.logger.name]) == 1


@pytest.mark.parametrize("problem", ["error", "deadline"])
async def test_a_new_player_goes_out_without_dj_roles_when_the_first_read_fails(problem, monkeypatch):
    world = LiveWorld(queue=[tune("b", 2)])
    world.people[1].roles = [NS(id=777)]
    world.bot.get_data = AsyncMock(side_effect=RuntimeError("fora"))
    if problem == "deadline":
        monkeypatch.setattr(player_call, "GUILD_DATA_DEADLINE_S", 0)
        world.bot.get_data = hangs
    panel = Panel(world.pool)
    sub = panel.open(panel.login(1))

    await panel.tick()

    (message,) = panel.got(sub)
    assert (message["type"], message["me"]["can"]["queue"]) == ("snapshot", False)


async def test_the_connection_that_ends_leaves_no_read_behind():
    world = LiveWorld()
    world.bot.get_data = hangs
    panel = Panel(world.pool)
    panel.open(panel.login(1))
    running = asyncio.ensure_future(panel.link.run())
    await panel.settle()
    (read,) = panel.link.reads.values()

    running.cancel()
    await panel.settle()

    assert read.cancelled()


# ------------------------------------------------------------------ custo e memória (PT-21, PT-22)


async def test_rounds_keep_a_gap_however_many_changes_arrive():
    _, panel, _ = await watching()
    gaps, rounds, free = [], [], asyncio.Event()
    real = panel.link.round

    async def counted():
        rounds.append(1)
        await real()

    async def pause(seconds):
        gaps.append(seconds)
        await free.wait()

    panel.link.round, panel.link.pause = counted, pause
    running = asyncio.ensure_future(panel.link.run())
    for _ in range(50):
        panel.say(type="ping")
        await asyncio.sleep(0)
    held = len(rounds)
    free.set()
    await panel.settle()
    running.cancel()

    assert held == 1
    assert len(rounds) > 1
    assert set(gaps) == {live.MIN_GAP_S}


async def test_one_person_with_an_error_does_not_stop_the_ones_after(monkeypatch, caplog):
    world = LiveWorld((1, 2))
    real = live.me_section

    def section(scene, member, **kw):
        if member.id == 1:
            raise RuntimeError("defeito")
        return real(scene, member, **kw)

    monkeypatch.setattr(live, "me_section", section)
    panel = Panel(world.pool)
    broken, fine = panel.open(panel.login(1)), panel.open(panel.login(2))
    for _ in range(3):
        await panel.tick()

    assert (panel.kinds(broken), panel.kinds(fine)) == ([], ["snapshot"])
    assert len([record for record in caplog.records if record.name == live.logger.name]) == 1


async def test_the_clock_still_goes_out_after_a_section_that_failed():
    world, panel, sub = await watching()
    good = tune("b", 2)
    broken = tune("c", 2)
    del broken.author  # a fila falha depois do relógio
    world.player.last_position = 90_000
    world.player.queue.append(broken)
    await panel.tick()
    failed = panel.got(sub)
    world.player.queue.clear()
    world.player.queue.append(good)
    await panel.tick()

    assert failed == []
    assert panel.got(sub)[0]["clock"]["position_ms"] >= 90_000


@pytest.mark.parametrize(
    ("change", "shown"),
    [
        (lambda world: (world.leave(2), world.people.pop(2)), (None, None)),
        (lambda world: setattr(world.people[2], "display_name", "Novo"), ("Novo", "avatar-2")),
        (lambda world: setattr(world.people[2], "avatar", NS(key="outro")), ("Pessoa 2", "outro")),
    ],
)
async def test_the_queue_goes_out_again_when_who_asked_changes(change, shown):
    world, panel, sub = await watching(queue=[tune("b", 2)])
    change(world)
    await panel.tick()
    await panel.tick()

    (patch,) = [message for message in panel.got(sub) if "queue" in message]
    person = patch["queue"]["items"][0]["requester"]
    assert (person["id"], person["name"], person["avatar"]) == ("2", *shown)


async def test_two_thousand_songs_are_read_once_per_queue_version(monkeypatch):
    built = []
    real = snapshot._item
    monkeypatch.setattr(snapshot, "_item", lambda track, scene: built.append(track) or real(track, scene))
    counted = []
    real_others = live.others_in_queue
    monkeypatch.setattr(live, "others_in_queue", lambda player, uid: counted.append(uid) or real_others(player, uid))
    world, panel, sub = await watching(queue=[tune(str(n)) for n in range(2_000)])
    first = len(built), len(counted)
    for _ in range(30):
        await panel.tick()
    quiet = len(built) - first[0], len(counted) - first[1]
    world.player.queue.rotate(1)
    await panel.tick()

    page = snapshot.QUEUE_PAGE
    assert first == (page + 1, 1)  # a página e a música atual
    assert quiet == (30, 0)  # só a música atual
    assert (len(built) - first[0] - quiet[0], len(counted)) == (page + 1, 2)
    assert panel.got(sub)[-1]["queue"]["total"] == 2_000


async def test_the_largest_message_fits_the_limit():
    wide = "\U0001f600" * 300
    world = LiveWorld((1,), queue=[tune(str(n), title=wide, author=wide) for n in range(2_000)])
    world.people[1].display_name = wide
    panel = Panel(world.pool)
    sizes = []
    panel.link._send = lambda text: asyncio.sleep(0, sizes.append(len(text.encode("utf-8"))))
    panel.open(panel.login(1))
    await panel.tick()

    assert 200_000 < max(sizes) <= 256 * 1024


async def test_a_hundred_slow_clients_hold_one_message_and_then_get_the_latest_state():
    world = LiveWorld(range(1, 101), queue=[tune(str(n)) for n in range(500)])
    panel = Panel(world.pool)
    subs = [panel.open(panel.login(uid)) for uid in range(1, 101)]
    await panel.tick()
    for sub in subs:
        assert panel.kinds(sub) == ["snapshot"]

    panel.stuck = asyncio.Event()
    world.player.volume = 1
    rounds = asyncio.ensure_future(panel.tick())
    held = []
    for step in range(200):
        world.player.volume = step % 100 + 1
        world.player.queue.rotate(1)
        await asyncio.sleep(0)
        held.append((len(panel.waiting), sum(map(len, panel.waiting))))
    panel.stuck.set()
    await rounds
    for sub in subs:
        panel.got(sub)
    await panel.tick()

    assert max(count for count, _ in held) == 1
    assert max(size for _, size in held) < 256 * 1024
    assert all(panel.got(sub)[0]["modes"]["volume"] == 100 for sub in subs)
    assert len(json.dumps(panel.link.feeds[world.player].sections)) < 256 * 1024


# ------------------------------------------------------------------ os pedidos que esperam o DJ


async def asking(**kw):
    """A pessoa 1 é DJ só pelo cargo e a 2 pede uma música, com a aprovação ligada."""
    world = LiveWorld(dj_role={1}, **kw)
    world.bot.get_data.return_value = {**world.bot.get_data.return_value, "queue_approval": True}
    world.service.sleep = AsyncMock(side_effect=asyncio.CancelledError)  # o prazo dos pedidos não passa aqui
    await world.service.enqueue(live_actor(2), [tune("x", 2)])
    return await watching(world)


@pytest.mark.regression
async def test_the_requests_of_others_do_not_go_out_with_old_settings():
    world, panel, sub = await asking()
    works, broken = world.bot.get_data, AsyncMock(side_effect=RuntimeError("fora"))
    world.bot.get_data = broken
    await panel.tick(live.ROLES_KNOWN_S + 1)
    hidden = panel.got(sub)[-1]["requests"]
    world.bot.get_data = works
    await world.service.enqueue(live_actor(3), [tune("y", 3)])
    world.bot.get_data = broken
    await panel.tick()
    kept = panel.kinds(sub)
    world.player.named_dj.add(1)  # este poder não vem da configuração
    await panel.tick()
    named = panel.got(sub)[-1]["requests"]
    world.player.named_dj.clear()
    world.bot.get_data = works
    await panel.tick()
    await panel.tick()

    assert (hidden, kept, len(named)) == ([], [], 2)
    assert len(panel.got(sub)[-1]["requests"]) == 2


@pytest.mark.regression
@pytest.mark.parametrize("quiet_s", [4.5, 20], ids=["between_reads", "after_an_outage"])
async def test_a_read_that_ends_while_a_frame_leaves_does_not_make_the_old_roles_new(quiet_s):
    """O cargo de DJ saiu da configuração: a leitura nova acaba no meio da rodada, que ainda leva os cargos da velha."""
    world = LiveWorld(dj_role={1})
    settings = {**world.bot.get_data.return_value, "queue_approval": True}
    world.bot.get_data.return_value = settings
    world.service.sleep = AsyncMock(side_effect=asyncio.CancelledError)
    world, panel, sub = await watching(world)
    send = panel.link._send

    async def slow(text):
        await panel.settle()
        await send(text)

    panel.link._send = slow
    if quiet_s > live.GUILD_DATA_S:
        world.bot.get_data = AsyncMock(side_effect=RuntimeError("fora"))
    await panel.tick(quiet_s)
    panel.got(sub)
    world.bot.get_data = AsyncMock(return_value={**settings, "djroles": []})
    await world.service.enqueue(live_actor(2), [tune("x", 2)])
    change_everything(world)
    for _ in range(3):
        await panel.tick(0.1)

    assert world.bot.get_data.await_count
    assert [m["requests"] for m in panel.got(sub) if m.get("requests")] == []


@pytest.mark.regression
async def test_the_message_about_the_person_with_requests_follows_the_contract():
    world, panel, sub = await asking()
    await world.service.enqueue(live_actor(3), [tune("y", 3)])
    await panel.tick()
    (me,) = panel.got(sub)

    assert (me["type"], len(me["requests"])) == ("me", 2)
    SpecChecker(load_spec()).validate({"$ref": "#/components/schemas/PlayerStreamFrame"}, {"to": [sub], **me})


@pytest.mark.regression
async def test_every_refused_tab_of_a_person_hears_about_it():
    panel = Panel(LiveWorld().pool)
    token = panel.login(1)
    subs = [panel.open(token) for _ in range(9)]

    await panel.tick()

    assert [len(panel.got(sub)) for sub in subs] == [1] * 9
