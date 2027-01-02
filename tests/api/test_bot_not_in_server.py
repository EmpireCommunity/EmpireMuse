"""Activity num servidor sem nenhum bot do pool (T-1250): ``bot_not_in_server`` com o convite, nunca por causa de uma queda."""

from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlsplit

import pytest

from empiremuse.api.player_results import refusal
from empiremuse.player.bring import bring_player
from empiremuse.player.call import resolve_call
from empiremuse.player.results import Actor
from tests.player.test_player_gateway import Pool, event, shard_guild
from tests.support.live_panel import Panel

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

HERE, PERMISSIONS = shard_guild(0), 2533601240804560


async def started(*, public=True):
    """Um bot de verdade, no ar e em nenhum servidor."""
    pool = Pool()
    pool.config["INVITE_PERMISSIONS"] = PERMISSIONS
    bot = pool.main_bot = pool.add()
    bot._connection.user = NS(id=900, name="Muse", avatar=None)
    bot._connection.application_id = 901
    bot.appinfo, bot.bot_ready = NS(bot_public=public), True
    await event(bot, "shard_ready", 0)
    return pool, bot


async def first_detached(pool, guild_id=HERE):
    panel = Panel(pool)
    sub = panel.open(panel.login(1, guild_id=guild_id))
    await panel.tick()
    (message,) = panel.got(sub)
    return panel, sub, message


async def test_no_bot_in_the_server_gives_the_invite_for_the_server_of_the_session():
    pool, _ = await started()

    _, _, message = await first_detached(pool)

    link = urlsplit(message.pop("invite_url"))
    assert message == {
        "type": "detached",
        "reason": "left_call",
        "can_queue": False,
        "queue_refusal": "bot_not_in_server",
    }
    assert f"{link.scheme}://{link.netloc}{link.path}" == "https://discord.com/oauth2/authorize"
    query = parse_qs(link.query)
    assert (query["client_id"], query["guild_id"], query["permissions"]) == (["901"], [str(HERE)], [str(PERMISSIONS)])


async def test_a_private_main_bot_has_no_link():
    pool, _ = await started(public=False)
    _, _, message = await first_detached(pool)
    assert (message["queue_refusal"], message["invite_url"]) == ("bot_not_in_server", None)


async def test_every_action_says_it_with_409():
    pool, _ = await started()
    actor = Actor(1, "activity", HERE)

    acted = await pool.service.pause(actor, expected_track="a")
    brought = await bring_player(pool, actor, HERE, checked=False, now=0, mark=lambda *a, **k: None)

    assert acted.code == brought.code == "bot_not_in_server"
    assert refusal(acted).status_code == 409


@pytest.mark.parametrize("unavailable", [False, True], ids=["person_away", "server_unavailable"])
async def test_with_a_bot_in_the_server_the_person_is_the_one_away(unavailable):
    pool, bot = await started()
    pool.ready(bot, HERE, [2]).unavailable = unavailable
    _, _, message = await first_detached(pool)
    assert (message["queue_refusal"], message["invite_url"]) == ("not_in_voice", None)


@pytest.mark.parametrize("down", ["not_ready", "gateway", "failed", "no_bots"])
async def test_an_outage_never_reads_as_not_in_the_server(down):
    pool, _ = await started()
    other = pool.add(950)
    await event(other, "shard_ready", 0)
    other.bot_ready = down != "not_ready"
    if down == "gateway":
        await event(other, "shard_disconnect", 0)
    elif down == "failed":
        pool.failed_bots["TOKEN_BOT_2"] = "token inválido"
    elif down == "no_bots":
        pool.bots.clear()

    _, _, message = await first_detached(pool)

    assert (message["reason"], message["queue_refusal"], message["invite_url"]) == (
        "bot_offline",
        "bot_unavailable",
        None,
    )


async def test_the_panel_and_the_commands_keep_not_in_voice():
    pool, bot = await started()
    _, _, message = await first_detached(pool, guild_id=None)
    assert (message["queue_refusal"], message["invite_url"]) == ("not_in_voice", None)
    assert resolve_call(pool, 1, HERE, bot_id=bot.user.id) == "not_in_voice"


async def test_the_screen_moves_on_when_the_bot_joins():
    pool, bot = await started()
    panel, sub, _ = await first_detached(pool)
    await panel.tick(5)
    quiet = panel.got(sub)

    pool.ready(bot, HERE, [2])
    await panel.tick(5)
    (message,) = panel.got(sub)

    assert quiet == []
    assert (message["type"], message["queue_refusal"], message["invite_url"]) == ("detached", "not_in_voice", None)
