"""Activity num servidor sem nenhum bot do pool (T-1250): ``bot_not_in_server`` com o convite, nunca por causa de uma queda."""

from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlsplit

import pytest

from empiremuse.api.player_results import refusal
from empiremuse.player.bring import bring_player
from empiremuse.player.call import pool_in_guild, resolve_call
from empiremuse.player.results import Actor
from empiremuse.utils.guild_ban import GuildBans
from tests.player.test_player_gateway import Pool, connection, event, shard_guild
from tests.support.live_panel import Panel

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

HERE, PERMISSIONS = shard_guild(0), 2533601240804560


async def gateway_ready(bot, shard_id=0):
    """O READY sem servidores, pelo código do disnake: ele avisa ``shard_connect`` e ``ready``, e nenhum ``shard_ready``."""
    state = bot._connection
    state.guild_ready_timeout, state.shard_ids = 0, range(bot.shard_count)
    state.shards_launched.set()
    user = {"id": str(state.user.id), "username": "Muse", "discriminator": "0", "avatar": None}
    state.parse_ready({"user": user, "guilds": [], "__shard_id__": shard_id})
    await state._ready_task
    await event(bot, "connect")  # os tratadores dos avisos andam


async def started(*, public=True, shard_count=1):
    """Um bot de verdade, no ar e em nenhum servidor."""
    pool = Pool()
    pool.config["INVITE_PERMISSIONS"] = PERMISSIONS
    bot = pool.main_bot = pool.add(shard_count=shard_count)
    bot._connection.application_id = 901
    bot.appinfo, bot.bot_ready = NS(bot_public=public), True
    connection(bot, closed=False)
    await gateway_ready(bot)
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


async def test_a_banned_server_gets_no_invite():
    pool, _ = await started()
    pool.guild_bans = GuildBans(pool)
    pool.guild_bans._records = {HERE: object()}
    _, _, message = await first_detached(pool)
    assert (message["queue_refusal"], message["invite_url"]) == ("bot_not_in_server", None)


@pytest.mark.regression
async def test_an_empty_shard_of_a_bot_with_servers_elsewhere_counts_as_known():
    """O disnake só avisa ``shard_ready`` dos shards com servidores: sem ele, o shard vazio parecia fora do ar para sempre."""
    pool, bot = await started(shard_count=2)
    pool.ready(bot, shard_guild(1), [2])
    assert not bot.gateway_up(HERE)
    assert pool_in_guild(pool, HERE) is False
    assert pool_in_guild(pool, shard_guild(1)) is True
    assert pool_in_guild(pool, shard_guild(3)) is None  # o shard 1 ainda não recebeu o READY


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


@pytest.mark.parametrize(
    "down", ["not_ready", "starting", "dropped", "reconnecting", "closed", "not_launched", "failed", "no_bots"]
)
async def test_an_outage_never_reads_as_not_in_the_server(down):
    pool, _ = await started()
    other = pool.add(950)
    other.bot_ready = down != "not_ready"
    connection(other, closed=down in ("dropped", "closed"))  # "closed": caiu e o aviso ainda não chegou
    if down != "starting":  # conexão aberta, à espera do primeiro READY
        await gateway_ready(other)
    if down in ("dropped", "reconnecting"):  # "reconnecting": conexão nova aberta, antes do READY ou do RESUMED
        await event(other, "shard_disconnect", 0)
    elif down == "not_launched":
        other.get_shard = lambda shard_id: None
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


@pytest.mark.parametrize("back", ["shard_connect", "shard_resumed"])
async def test_after_a_drop_the_answer_returns_with_the_shard(back):
    pool, bot = await started()
    await event(bot, "shard_disconnect", 0)
    assert pool_in_guild(pool, HERE) is None
    await event(bot, back, 0)
    assert pool_in_guild(pool, HERE) is False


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
