"""Abertura da Activity com o player ocioso."""

import asyncio
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import disnake
import pytest

from empiremuse.cogs.music import Music
from empiremuse.player.bring import JOIN_GRACE_S
from empiremuse.player.refs import RefStore
from empiremuse.player.results import Actor, Done
from empiremuse.player.search import PlayerSearch
from empiremuse.utils.music.models import playback_steps
from tests.support.player_world import Player, World, song

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]


@pytest.fixture
def world(monkeypatch):
    world = World(people=1)
    world.without_player()
    monkeypatch.setattr(disnake, "VoiceChannel", type(world.channel))
    monkeypatch.setattr(playback_steps, "go_idle", AsyncMock())
    return world


async def open_player(world):
    world.service.open_activity(1, 1)
    await asyncio.gather(*world.service._tasks)


async def test_opens_once_and_waits_for_music(world):
    started, release = asyncio.Event(), asyncio.Event()

    async def read(*args, **kwargs):
        started.set()
        await release.wait()
        return world.guild_data

    world.bot.get_data.side_effect = read
    world.service.open_activity(1, 1)
    await started.wait()
    world.join(2)
    world.service.open_activity(1, 2)
    release.set()
    await asyncio.gather(*world.service._tasks)
    assert world.player.done == [("connect", 50)]
    assert not world.player.queue and world.player.current is None
    playback_steps.go_idle.assert_awaited_once_with(world.player)


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("away", "not_in_voice"),
        ("stage", "not_in_voice"),
        ("bot", "already_here"),
        ("elsewhere", "no_player"),
        ("permission", "no_voice_permission"),
        ("blocked", "banned"),
        ("resuming", "resuming"),
    ],
)
async def test_skips_unavailable_call(world, case, code, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="empiremuse.player.activity")
    if case == "away":
        world.people[1].voice = None
    elif case == "stage":
        monkeypatch.setattr(disnake, "VoiceChannel", disnake.TextChannel)
    elif case == "bot":
        world.guild.me.voice = world.people[1].voice
    elif case == "elsewhere":
        world.bot.music.players[1] = world.player
        world.player.channel_id = 51
    elif case == "permission":
        world.bot_perms["connect"] = False
    elif case == "resuming":
        world.bot.music.players[1] = world.player
        world.player.channel_id, world.player._session_resuming = None, True
    else:
        monkeypatch.setattr(world.service, "_banned", lambda uid: True)
    await open_player(world)
    assert not world.created
    assert not world.player.done
    playback_steps.go_idle.assert_not_awaited()
    [record] = caplog.records
    assert (record.levelno, record.args) == (logging.INFO, (code,))


async def test_leaving_during_creation_discards_the_idle_player(world):
    cog = world.bot.get_cog("Music")
    build = cog.build_player

    async def leave(*args, **kwargs):
        player = await build(*args, **kwargs)
        world.people[1].voice = None
        world.channel.voice_states.pop(1)
        return player

    cog.build_player = leave
    await open_player(world)
    assert world.player.done == ["destroy"]
    assert not world.bot.music.players


def real_creation(world):
    """O ``build_player`` de verdade; o nó só registra o player dublê, ou devolve o que o servidor já tem."""
    music = world.cog(Music)
    music.get_best_node = AsyncMock(return_value=NS(identifier="LOCAL"))
    world.bot.get_cog = lambda name: music
    data = {"prefix": None, "custom_skins": {}, "custom_skins_static": {}}
    world.bot.get_global_data = AsyncMock(return_value=data)
    world.bot.default_prefix = "!"
    world.guild_data["player_controller"]["message_id"] = None
    world.guild_data.update(default_player_volume=100, enable_restrict_mode=False, autoplay=False)
    world.pool.check_skin = world.pool.check_static_skin = lambda skin: skin
    music.extra_hints = []

    def get_player(guild_id, **kwargs):
        if (player := world.bot.music.players.get(guild_id)) is None:
            player = Player(world, None, [], channel_id=None, text_channel=kwargs["channel"], message=NS())
            player.setup_hints = player.process_hint = Mock()
            player.apply_permanent_voice_status = AsyncMock()
            world.created.append(player)
            world.player = world.bot.music.players[guild_id] = player
        return player

    world.bot.music.get_player = get_player


async def test_a_creation_that_fails_after_registering_is_undone_and_retried(world, monkeypatch):
    real_creation(world)
    world.guild_data["default_player_volume"] = 50
    monkeypatch.setattr(Player, "set_volume", AsyncMock(side_effect=OSError))
    await open_player(world)
    assert world.player.done == ["destroy"] and not world.bot.music.players

    monkeypatch.setattr(Player, "set_volume", AsyncMock())
    await open_player(world)
    assert len(world.created) == 2 and world.player.done == [("connect", 50)]


async def test_a_refusal_keeps_the_player_resumed_during_creation(world):
    real_creation(world)

    async def resume(*args, **kwargs):
        world.bot.music.get_player(1, channel=None)  # a retomada registra e termina antes de a criação chegar ao nó
        world.leave(1)
        return data

    data = world.bot.get_global_data.return_value
    world.bot.get_global_data.side_effect = resume
    await open_player(world)
    assert len(world.created) == 1 and world.bot.music.players[1] is world.player
    assert world.player.done == []


@pytest.mark.regression
async def test_failed_command_creation_removes_its_own_player(world, monkeypatch):
    real_creation(world)
    world.guild_data["default_player_volume"] = 50
    monkeypatch.setattr(Player, "set_volume", AsyncMock(side_effect=OSError))
    inter = world.inter(1)
    with pytest.raises(OSError):
        await world.bot.get_cog("Music").create_player(inter, world.bot, world.guild, inter.channel)
    assert world.player.done == ["destroy"] and not world.bot.music.players


def busy_bot(world, *, channel_id=51, **state):
    """Outro bot nosso no servidor, com um player noutra call."""
    channel = NS(id=channel_id, members=[], voice_states={})
    guild = NS(**{**vars(world.guild), "me": NS(id=901, voice=NS(channel=channel))})
    player = Player(world, None, [], channel_id=channel_id, **state)
    bot = NS(**{**vars(world.bot), "identifier": "0", "user": NS(id=901), "music": NS(players={1: player})})
    bot.get_guild = lambda gid: guild if gid == 1 else None
    world.pool.get_all_bots = lambda: [bot, world.bot]
    return player


@pytest.mark.regression
@pytest.mark.parametrize("state", [{"radio_id": "901:1", "keep_connected": True}, {}])
async def test_a_bot_busy_in_another_call_does_not_stop_a_free_one(world, state):
    busy = busy_bot(world, **state)
    await open_player(world)
    assert world.player.done == [("connect", 50)] and not busy.done


@pytest.mark.regression
async def test_two_people_opening_together_both_get_an_answer(world):
    """A segunda pessoa não é esquecida só porque a primeira, fora de call, ainda está sendo atendida."""
    world.join(2)
    world.leave(1)
    world.service.open_activity(1, 1)
    world.service.open_activity(1, 2)
    await asyncio.gather(*world.service._tasks)
    assert world.player.done == [("connect", 50)]


class Sessions:
    """As sessões da Activity: quem tem uma aberta."""

    def __init__(self, *people):
        self.people, self.closed = set(people), False

    def has_session(self, guild_id, user_id):
        return (guild_id, user_id) in self.people

    async def is_open(self, guild_id, user_id):
        return self.has_session(guild_id, user_id) and not self.closed


@pytest.fixture
def entering(world):
    """A Activity já aberta por 1, que ainda não está em call; o evento chega por dois bots."""
    world.pool.activity_instances = Sessions((1, 1))
    world.service.sleep = AsyncMock()
    listener = world.cog(Music).activity_call_entered

    async def enter(uid=1, *, before=None):
        member = world.join(uid)
        for _ in range(2):
            await listener(member, NS(channel=before), member.voice)
        await asyncio.gather(*world.service._tasks)

    world.leave(1)
    return enter


@pytest.mark.regression
async def test_opened_before_the_call_joins_when_the_person_enters_it(world, entering):
    await open_player(world)
    assert not world.created
    await entering()
    assert world.player.done == [("connect", 50)] and len(world.created) == 1


async def test_only_an_entry_of_someone_with_the_activity_open_counts(world, entering):
    await entering(2)
    await entering(1, before=world.channel)  # mudo, câmera: não é uma entrada
    world.pool.activity_instances.closed = True
    await entering(1)
    assert not world.created


@pytest.mark.regression
async def test_a_stop_is_respected_until_a_new_entry(world, entering):
    await entering()
    assert (await world.do.stop(Actor(1, "activity", 1))).__class__ is Done
    await world.player.closing
    world.guild.me.voice = None
    await entering(1, before=world.channel)
    assert len(world.created) == 1 and not world.bot.music.players
    world.leave(1)
    await entering()
    assert len(world.created) == 2


@pytest.mark.regression
async def test_a_late_event_while_discord_answers_is_the_same_entry(world, entering, monkeypatch):
    """O evento de um bot atrasado chega durante a consulta ao Discord: uma entrada, uma tentativa."""
    asked, answer = asyncio.Event(), asyncio.Event()

    async def is_open(guild_id, user_id):
        asked.set()
        await answer.wait()
        return True

    attempt = AsyncMock()
    monkeypatch.setattr("empiremuse.player.activity.join_activity", attempt)
    world.pool.activity_instances.is_open = is_open
    world.join(1)
    world.service.entered_call(1, 1)
    await asked.wait()
    world.service.entered_call(1, 1)
    answer.set()
    await asyncio.gather(*world.service._tasks)
    attempt.assert_awaited_once_with(world.service, 1, 1)


@pytest.mark.regression
async def test_the_queue_of_another_call_is_not_brought_along(world):
    """Um player que perdeu a call dele ainda tem a fila: ela não toca na call de quem só abriu a Activity."""
    world.bot.music.players[1] = world.player
    world.player.channel_id = None
    world.player.queue.append(song("de-outra-call", 2))
    await open_player(world)
    assert not world.player.done and len(world.player.queue) == 1


async def enter_with_the_real_player(world, monkeypatch):
    """Abre a Activity com o ``LavalinkPlayer`` de verdade e devolve o player criado."""
    from empiremuse.utils.music.models import LavalinkPlayer

    real_creation(world)
    bot, guild, loop = world.bot, world.guild, asyncio.get_running_loop()
    monkeypatch.undo()  # o ``go_idle`` de verdade
    monkeypatch.setattr(disnake, "VoiceChannel", type(world.channel))
    guild.voice_client = None
    bot.loop, bot.dispatch, bot.spotify, bot.intents = loop, Mock(), None, disnake.Intents.default()
    bot.config = {
        **getattr(bot, "config", {}),
        "HINT_RATE": 9,
        "LASTFM_KEY": "",
        "LASTFM_SECRET": "",
        "IDLE_TIMEOUT": 180,
    }
    world.pool.default_skin = world.pool.default_static_skin = "padrao"
    world.pool.player_skins = world.pool.player_static_skins = {"padrao": Mock()}
    bot.player_skins = bot.player_static_skins = world.pool.player_skins
    bot.get_channel = lambda _id: world.channel
    node, made = NS(identifier="LOCAL", info={"sourceManagers": []}, players={}), []

    def get_player(guild_id, *, cls, node_id, **kwargs):
        player = bot.music.players[guild_id] = cls(bot, guild_id, node, **kwargs)
        made.append(player)
        return player

    async def enter(**_kwargs):
        guild.me.voice = NS(channel=world.channel, mute=False, suppress=False)

    bot.music.get_player = get_player
    world.channel.connect = AsyncMock(side_effect=enter)
    monkeypatch.setattr(LavalinkPlayer, "idling_mode", AsyncMock())
    monkeypatch.setattr(LavalinkPlayer, "hook_events", AsyncMock())
    await open_player(world)
    (player,) = made
    return player


@pytest.mark.regression
async def test_the_real_player_enters_the_call_and_waits_idle(world, monkeypatch):
    """O ``LavalinkPlayer`` não tem ``radio_id``: o dublê o tinha, e toda entrada quebrava no bot no ar."""
    adding = PlayerSearch(world.pool, RefStore(lambda: 0.0)).queueing
    before = adding(Actor(1, "panel"))
    player = await enter_with_the_real_player(world, monkeypatch)
    assert before == adding(Actor(1, "activity", 1)) == {"can_queue": True, "queue_refusal": None}
    assert world.guild.me.voice is not None and player.channel_id == 50
    assert player.idle_endtime is not None and not player.is_closing


@pytest.mark.regression
@pytest.mark.parametrize("actor", [Actor(1, "panel"), Actor(1, "activity", 1)], ids=["panel", "activity"])
async def test_a_player_that_lost_the_call_does_not_promise_to_take_a_song(world, monkeypatch, actor):
    """O bot fora da call com o player ainda marcado como conectado: a prévia diz o mesmo que o pedido."""
    player = await enter_with_the_real_player(world, monkeypatch)
    world.guild.me.voice = None
    world.now += JOIN_GRACE_S
    asked = await world.service.enqueue(actor, [song("x")])
    assert player.is_connected and asked.code == "no_player"
    preview = PlayerSearch(world.pool, RefStore(lambda: 0.0)).queueing(actor)
    assert preview == {"can_queue": False, "queue_refusal": "no_player"}
