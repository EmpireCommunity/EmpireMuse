"""O shard do servidor e o cache de um ``BotCore`` de verdade (PT-04): quem pode agir quando um shard cai, depois de um READY novo e com
dois bots do pool na mesma call. Nada conecta: os eventos do gateway são disparados à mão e os servidores são ``Guild`` do disnake."""

import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import disnake
import pytest
from disnake.ext import commands

from empiremuse.player.call import away_player, look, read_standing, resolve_call
from empiremuse.player.results import Actor, Done, Refused, Voted
from empiremuse.player.service import PlayerControlService
from empiremuse.player.votes import call_listeners
from empiremuse.utils.client import BotCore
from tests.support.player_world import Player, song

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

CONNECT, MOVE = (
    str(disnake.Permissions(view_channel=True, connect=True).value),
    str(disnake.Permissions(move_members=True).value),
)
DJ_ROLE, CALL = 70, 50


def guild_payload(guild_id, bot_id, people, *, dj=()):
    def member(uid):
        return {
            "user": {"id": str(uid), "username": f"p{uid}", "discriminator": "0", "avatar": None, "bot": uid == bot_id},
            "roles": [str(DJ_ROLE)] if uid in dj else [],
            "joined_at": "2024-01-01T00:00:00+00:00",
            "deaf": False,
            "mute": False,
            "flags": 0,
        }

    def voice(uid):
        flags = dict.fromkeys(("deaf", "mute", "self_deaf", "self_mute", "self_video", "suppress"), False)
        return flags | {"user_id": str(uid), "channel_id": str(CALL), "session_id": "s"}

    colors = {"primary_color": 0, "secondary_color": None, "tertiary_color": None}
    role = {
        "color": 0,
        "colors": colors,
        "hoist": False,
        "position": 0,
        "managed": False,
        "mentionable": False,
        "flags": 0,
    }
    channel = {"id": str(CALL), "type": 2, "name": "call", "position": 0, "permission_overwrites": []}
    return {
        "id": str(guild_id),
        "name": "servidor",
        "owner_id": "7",
        "roles": [
            role | {"id": str(guild_id), "name": "@everyone", "permissions": CONNECT},
            role | {"id": str(DJ_ROLE), "name": "move", "permissions": MOVE},
        ],
        "channels": [channel | {"bitrate": 64000, "user_limit": 0}],
        "members": [member(uid) for uid in (bot_id, *people)],
        "voice_states": [voice(uid) for uid in (bot_id, *people)],
        "member_count": len(people) + 1,
        "emojis": [],
        "features": [],
    }


class Pool:
    """Bots de verdade com um player cada; ``bot(n, people)`` cria o servidor do shard ``n`` com aquelas pessoas na call."""

    def __init__(self):
        self.bots, self.config, self.loop = [], {"OWNER_IDS": "", "YOUTUBE_TRACK_COOLDOWN": 0}, None
        self.radio = NS(jukebox=None)
        self.main_bot, self.failed_bots = None, {}
        self.now = 1000.0
        self.service = self.player_control = PlayerControlService(self, now=lambda: self.now)

    def get_all_bots(self):
        return self.bots

    def add(self, bot_id=900, *, shard_count=1):
        intents = disnake.Intents(guilds=True, voice_states=True, members=True)
        bot = BotCore(
            command_prefix=commands.when_mentioned,
            intents=intents,
            pool=self,
            identifier=str(bot_id),
            shard_count=shard_count,
        )
        bot._connection.shard_count = shard_count
        bot._connection.user = NS(id=bot_id)
        bot.music = NS(players={})
        bot.get_data, bot.is_owner = AsyncMock(return_value={"djroles": []}), AsyncMock(return_value=False)
        self.bots.append(bot)
        return bot

    def ready(self, bot, guild_id, people, **kw):
        """O servidor como o READY o monta: um objeto ``Guild`` novo no cache."""
        guild = disnake.Guild(
            data=guild_payload(guild_id, bot._connection.user.id, people, **kw), state=bot._connection
        )
        bot._connection._add_guild(guild)
        return guild

    def play(self, bot, guild, **state):
        world = NS(bot=bot, guild=guild, channel=guild.get_channel(CALL))
        player = bot.music.players[guild.id] = Player(world, song("a", 1), [], guild_id=guild.id, **state)
        return player


async def event(bot, name, *args):
    bot.dispatch(name, *args)
    for _ in range(5):  # o tratador e a conta dos votos que ele refaz
        await asyncio.sleep(0)


def connection(bot, *, closed):
    """O estado da conexão que o disnake mostra em ``get_shard``."""
    bot.get_shard = lambda shard_id: NS(is_closed=lambda: closed)


def shard_guild(shard):
    return (shard << 22) | 1  # com dois shards, o servidor cai no shard deste número


async def test_an_action_long_after_ready_is_still_accepted(monkeypatch):
    pool = Pool()
    bot = pool.add()
    guild = pool.ready(bot, shard_guild(0), [1, 2])
    pool.play(bot, guild)
    actor = Actor(1, guild_id=guild.id, bot_id=900)
    assert (await pool.service.pause(actor, expected_track="a")).code == "bot_unavailable"  # antes do ready
    await event(bot, "shard_ready", 0)
    later = time.perf_counter() + 60
    monkeypatch.setattr(time, "perf_counter", lambda: later)
    pool.now += 60
    assert isinstance(await pool.service.pause(actor, expected_track="a"), Done)


async def test_a_silent_connection_is_dropped_after_50_seconds():
    assert Pool().add()._connection.heartbeat_timeout == 50


async def test_one_shard_down_refuses_only_its_servers():
    pool = Pool()
    bot = pool.add(shard_count=2)
    guilds = [pool.ready(bot, shard_guild(shard), [1]) for shard in (0, 1)]
    for shard, guild in enumerate(guilds):
        pool.play(bot, guild)
        await event(bot, "shard_ready", shard)
    await event(bot, "shard_disconnect", 1)

    async def answers():
        return [await pool.service.seek(Actor(1, guild_id=g.id, bot_id=900), 5_000, expected_track="a") for g in guilds]

    up, down = await answers()
    assert isinstance(up, Done) and isinstance(down, Refused) and down.code == "bot_unavailable"
    assert resolve_call(pool, 1).guild_id == guilds[0].id  # sem servidor (painel), o cache do shard caído não conta
    await event(bot, "shard_resumed", 1)
    assert all(isinstance(answer, Done) for answer in await answers())
    assert resolve_call(pool, 1) == "ambiguous_call"


@pytest.mark.parametrize("arrival", ["guild_available", "guild_join"])
@pytest.mark.parametrize("closed", [False, True])
async def test_a_server_that_arrives_without_shard_ready_counts_only_with_the_connection_open(arrival, closed):
    """O primeiro servidor de um shard vazio, ou os que chegam depois da espera do READY, não têm ``shard_ready``; o aviso atrasado de
    um servidor depois da queda não põe o shard de pé."""
    pool = Pool()
    bot = pool.add()
    guild = pool.ready(bot, shard_guild(0), [1])
    connection(bot, closed=closed)
    await event(bot, arrival, guild)
    assert bot.gateway_up(guild.id) is not closed


async def one_vote_of_four(pool, bot):
    """Um voto para pular, de quatro pessoas, e a queda do shard logo depois."""
    guild = pool.ready(bot, shard_guild(0), [1, 2, 3, 4])
    connection(bot, closed=False)
    player = pool.play(bot, guild)
    player.current.requester = 4
    await event(bot, "shard_ready", 0)
    assert isinstance(await pool.service.vote_skip(Actor(1, guild_id=guild.id, bot_id=900), expected_track="a"), Voted)
    await event(bot, "shard_disconnect", 0)
    return guild.id, player


@pytest.mark.parametrize("back", ["shard_ready", "shard_resumed", "guild_available", "guild_join"])
async def test_votes_wait_for_the_shard_and_are_counted_when_it_returns(back):
    pool = Pool()
    bot = pool.add()
    guild_id, player = await one_vote_of_four(pool, bot)
    pool.ready(bot, guild_id, [1, 2])  # quem ficou: um voto de dois basta
    if back.startswith("guild_"):
        await event(bot, "shard_connect", 0)  # o READY novo; só o servidor que chega depois dele conta
    await pool.service.settle(player)
    assert call_listeners(player) is None and player.done == []
    # qualquer servidor que prova que o shard voltou vale para todos os players dele
    await event(bot, back, 0 if back.startswith("shard") else pool.ready(bot, guild_id + 1, [5]))
    assert player.done == ["track_end", "next"]


async def test_votes_of_a_server_that_arrives_after_its_shard_are_counted_when_it_arrives():
    pool = Pool()
    bot = pool.add()
    guild_id, player = await one_vote_of_four(pool, bot)
    bot._connection._remove_guild(bot.get_guild(guild_id))
    await event(bot, "shard_ready", 0)
    assert player.done == []
    await event(bot, "guild_available", pool.ready(bot, guild_id, [1, 2]))
    assert player.done == ["track_end", "next"]


async def test_after_a_new_ready_roles_voice_and_voters_are_the_new_ones():
    """O READY troca o objeto ``Guild``, e o ``player.guild`` é sempre o do cache."""
    pool = Pool()
    bot = pool.add()
    old = pool.ready(bot, shard_guild(0), [1, 2, 3], dj=[1])
    player = pool.play(bot, old)
    await event(bot, "shard_ready", 0)
    call = resolve_call(pool, 1, old.id, bot_id=900)
    before = look(call, 1)
    assert read_standing(before.member, player, before.channel, {}).move_members

    new = pool.ready(bot, old.id, [1, 4], dj=[4])
    assert player.guild is new and new is not old
    after = look(call, 1)
    assert after.member.guild is new and not read_standing(after.member, player, after.channel, {}).move_members
    assert look(call, 2) == "other_call" and resolve_call(pool, 2, old.id) == "not_in_voice"
    assert {listener.user_id for listener in call_listeners(player)} == {1, 4}


async def test_with_two_bots_in_one_call_the_action_reaches_the_bot_of_the_message():
    pool = Pool()
    players = []
    for bot_id in (900, 901):
        bot = pool.add(bot_id)
        guild = pool.ready(bot, shard_guild(0), [1])
        players.append(pool.play(bot, guild))
        await event(bot, "shard_ready", 0)
    await pool.service.pause(Actor(1, "button", guild.id, bot_id=901), expected_track="a")
    assert [player.paused for player in players] == [False, True]


async def test_the_player_sees_the_server_of_the_last_ready():
    pool = Pool()
    bot = pool.add()
    player = pool.play(bot, pool.ready(bot, 1, [1]))
    fresh = pool.ready(bot, 1, [1, 2])
    assert player.guild is fresh and len(player.guild.me.voice.channel.members) == 3
    bot._connection._remove_guild(fresh)
    assert player.guild is fresh  # fora do cache só serve para encerrar o player


@pytest.mark.parametrize(
    ("last_calls", "chosen"),
    [((CALL, None), 900), ((None, CALL), 901), ((None, None), None)],
    ids=["first_bots_last_call", "second_bots_last_call", "no_way_to_tell"],
)
async def test_the_panel_click_with_two_bots_out_of_the_call_picks_the_last_call_of_the_person(last_calls, chosen):
    pool = Pool()
    for bot_id, last_call in zip((900, 901), last_calls):
        bot = pool.add(bot_id)
        guild = pool.ready(bot, shard_guild(0), [1])
        pool.play(bot, guild, last_channel=NS(id=last_call))
        await event(bot, "shard_ready", 0)
        guild._voice_states.pop(bot_id)
    found = away_player(pool, shard_guild(0), 1)
    assert (found.bot.user.id if found else None) == chosen
    assert away_player(pool, shard_guild(0), 2) is None  # fora de qualquer call do servidor


@pytest.mark.regression
@pytest.mark.parametrize("arrival", ["guild_available", "guild_join"])
@pytest.mark.parametrize("back", ["shard_connect", "shard_resumed", "shard_ready"])
async def test_a_server_that_arrives_while_the_shard_reconnects_does_not_bring_it_up(arrival, back):
    """Depois da queda a conexão nova já está aberta antes do READY ou do RESUMED: um servidor que chega nesse meio não prova nada."""
    pool = Pool()
    bot = pool.add()
    guild = pool.ready(bot, shard_guild(0), [1])
    connection(bot, closed=False)
    await event(bot, "shard_ready", 0)
    await event(bot, "shard_disconnect", 0)
    await event(bot, arrival, guild)
    assert not bot.gateway_up(guild.id)
    await event(bot, back, 0)
    await event(bot, arrival, guild)
    assert bot.gateway_up(guild.id)
