"""Uma call de verdade o bastante para o ``PlayerControlService``: pool, bot, servidor, canal, pessoas e um player que registra o que
fez. As pessoas têm ids 1, 2, …; o bot que toca é o 900. O relógio é ``world.now`` (nada de relógio real). ``world.do`` é o serviço
com a expectativa preenchida: quem age viu a música de agora. ``inter`` e ``cog`` montam o comando de uma pessoa sobre a mesma call,
para comparar comando e serviço."""

from __future__ import annotations

import asyncio
import inspect
from collections import deque
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

from empiremuse.i18n.service import get_i18n
from empiremuse.player.control_lock import ControlLock
from empiremuse.player.requests import RequestBook
from empiremuse.player.service import PlayerControlService, track_id_of
from empiremuse.player.track_queue import TrackQueue
from empiremuse.rules.skip_vote import SongVotes
from empiremuse.utils.music.models import LavalinkPlayer
from empiremuse.utils.music.models.player_taste import PlayerTasteMixin

BOT_ID = 900


def song(uid: str, requester: int = 1, *, duration: int = 200_000, autoplay: bool = False, stream: bool = False):
    info = {"extra": {"track_loops": 0}, "sourceName": "soundcloud"}
    return NS(
        unique_id=uid,
        requester=requester,
        info=info,
        duration=duration,
        autoplay=autoplay,
        is_stream=stream,
        title=f"Música {uid}",
        single_title=f"Música {uid}",
        uri=f"https://example.com/{uid}",
        search_uri="",
        author="Artista",
        thumb="",
        playlist_name="",
        playlist_url="",
    )


class Player(PlayerTasteMixin):
    play_generation = 0  # como o ``wavelink.Player``, cujo ``stop`` alguns testes usam

    def __init__(self, world: "World", current, queue, **state):
        self.world, self.bot, self.guild_id, self.last_channel = world, world.bot, 1, world.channel
        self._last_guild, self.current, self.last_track = world.guild, current, current
        self.queue, self.played, self.queue_autoplay = TrackQueue(queue, epoch=1), deque(), deque()
        self.votes, self.loop, self.locked, self.is_closing, self.paused = SongVotes(), False, False, False, False
        self.dj, self.named_dj, self.player_creator, self.restrict_mode = set(), set(), None, False
        self.control_lock, self.position, self.keep_connected, self.autoplay = ControlLock(), 0, False, False
        # sem ``radio_id``, como o ``LavalinkPlayer``: só o player da rádio 24 h o tem
        self.radio_mode = self.station = self.queue_undo = None
        self.radio_epoch, self.failed_tracks, self.update = 0, deque(), False
        self.requests = RequestBook()
        self.channel_id, self.joined_at = world.channel.id, None
        self.stage_title_event, self.start_time, self.ignore_np_once, self.is_previows_music = False, None, False, False
        self.tr, self.done, self.logs = get_i18n().for_locale("pt-BR"), [], []
        self.controller_link, self.static, self.text_channel, self.has_thread = "", False, None, False
        self._session_resuming, self._erasure_unsaved = False, False
        self.update_stage_topic, self.process_rpc, self.update_message = AsyncMock(), AsyncMock(), AsyncMock()
        for name, value in state.items():
            setattr(self, name, value)

    guild = LavalinkPlayer.guild
    is_connected = LavalinkPlayer.is_connected

    def set_command_log(self, text="", emoji="", controller=False):
        self.logs.append(text)

    async def track_end(self, ignore_track_loop=False):
        self.done.append("track_end")
        self.votes = SongVotes()

    async def process_next(self, inter=None, force_np=False, start_paused=False):
        self.done.append("next")
        self.current = self.last_track = self.queue.popleft() if self.queue else None

    async def destroy(self, *, force=False, inter=None):
        """Só agenda o fechamento, como o de verdade: o player sai do servidor depois."""
        self.done.append("destroy")
        self.closing = asyncio.get_running_loop().create_task(self.close())

    async def close(self):
        self.is_closing = True
        for _ in range(5):
            await asyncio.sleep(0)  # a mensagem, a call e o Lavalink
        self.world.bot.music.players.pop(self.guild.id, None)

    async def connect(self, channel_id, self_deaf=False):
        self.done.append(("connect", channel_id))
        self.channel_id, self.guild.me.voice = channel_id, NS(channel=self.world.channel, mute=False, suppress=False)

    async def seek(self, position):
        self.done.append(("seek", position))
        self.position = position

    async def set_pause(self, pause):
        self.done.append(("pause", pause))
        self.paused = pause

    async def set_volume(self, value):
        self.done.append(("volume", value))


class Seen:
    """As operações do serviço para quem viu a música que toca agora."""

    def __init__(self, world: "World"):
        self.world = world

    def __getattr__(self, name):
        operation = getattr(self.world.service, name)

        async def call(*args, **kwargs):
            if "expected_track" in inspect.signature(operation).parameters:
                kwargs.setdefault("expected_track", track_id_of(self.world.player))
            return await operation(*args, **kwargs)

        return call


class World:
    """``people`` pessoas na call do bot; ``movers`` têm mover membros; ``dj_role`` têm o cargo DJ do servidor."""

    def __init__(
        self,
        people=3,
        *,
        current="atual",
        requester=1,
        queue=(),
        movers=(),
        dj_role=(),
        staff=(),
        player=Player,
        **state,
    ):
        self.now, self.movers, self.staff, self.dj_role = 1000.0, set(movers), set(staff), set(dj_role)
        self.people, self.gateway, self.do = {}, True, Seen(self)
        self.new_guild()
        self.bot = NS(
            user=NS(id=BOT_ID),
            identifier="a",
            gateway_up=lambda guild_id: self.gateway,
            guilds_known=lambda guild_id: self.gateway,
            bot_ready=True,
            music=NS(players={}),
            get_data=AsyncMock(
                return_value={
                    "djroles": ["777"],
                    "player_controller": {"channel": None},
                    "check_other_bots_in_vc": False,
                }
            ),
            is_owner=AsyncMock(return_value=False),
            config={"YOUTUBE_TRACK_COOLDOWN": 0, "QUEUE_MAX_ENTRIES": 0},
            get_guild=lambda gid: self.guild if gid == 1 else None,
            guilds=[self.guild],
            get_channel=lambda cid: self.guild.get_channel(cid),
            get_color=lambda *_: 0,
            get_cog=lambda name: None,
            dispatch=Mock(),
        )
        for uid in range(1, people + 1):
            self.join(uid)
        track = song(current, requester) if current else None
        self.player = self.bot.music.players[1] = player(self, track, list(queue), **state)
        self.pool = NS(
            get_all_bots=lambda: [self.bot],
            main_bot=None,
            failed_bots={},
            radio=NS(jukebox=None),
            i18n=get_i18n(),
            song_select_cooldown=NS(get_bucket=lambda inter: NS(update_rate_limit=lambda: None)),
        )
        self.bot.pool = self.pool
        self.service = self.pool.player_control = PlayerControlService(self.pool, now=lambda: self.now)

    def new_guild(self):
        """O servidor e a call vazios, com o bot nela: o que um READY novo põe no cache no lugar dos antigos."""
        self.people = {}
        channel = self.channel = NS(id=50, members=[], voice_states={})
        channel.user_limit, self.bot_perms = (
            0,
            dict.fromkeys(("speak", "view_channel", "send_messages", "embed_links"), True),
        )
        channel.permissions_for = lambda member: NS(
            **({"connect": True} | self.bot_perms), move_members=member.id in self.movers
        )
        self.guild = NS(
            id=1,
            me=NS(
                id=BOT_ID,
                voice=NS(channel=channel, mute=False, suppress=False),
                guild_permissions=NS(move_members=False),
            ),
            get_member=self.people.get,
            get_channel=lambda cid: channel if cid == channel.id else None,
            preferred_locale="pt-BR",
        )

    def member(self, uid):
        perms = NS(administrator=False, manage_guild=False, manage_channels=uid in self.staff, move_members=False)
        roles = [NS(id=777)] if uid in self.dj_role else []
        voice = NS(channel=self.channel, self_deaf=False, deaf=False)
        return NS(
            id=uid, bot=False, voice=voice, guild_permissions=perms, roles=roles, mention=f"<@{uid}>", guild=self.guild
        )

    def join(self, uid, *, deaf=False):
        member = self.people.get(uid) or self.member(uid)
        member.voice = NS(channel=self.channel, self_deaf=deaf, deaf=False)
        self.people[uid] = member
        if member not in self.channel.members:
            self.channel.members.append(member)
        self.channel.voice_states[uid] = member.voice
        return member

    def leave(self, uid):
        member = self.people[uid]
        self.channel.members.remove(member)
        self.channel.voice_states.pop(uid, None)
        member.voice = None

    def without_player(self):
        """O bot fora da call e sem player; ``created`` conta os que nascem (sem música, ainda sem conectar)."""
        self.guild.me.voice, self.created = None, []
        self.bot.music.players.clear()
        self.guild_data = self.bot.get_data.return_value

        async def read(*_, **__):
            await asyncio.sleep(0)  # como o banco: outro pedido anda enquanto este lê
            return self.guild_data

        self.bot.get_data = AsyncMock(side_effect=read)

        async def build_player(member, bot, guild, channel, *, guild_data, node, on_created=None):
            player = Player(self, None, [], channel_id=None, player_creator=member.id, text_channel=channel)
            self.created.append(player)
            self.player = bot.music.players[1] = player
            if on_created is not None:
                on_created(player)
            return player

        cog = NS(build_player=build_player, get_best_node=AsyncMock(return_value=NS()))
        self.bot.guilds, self.bot.get_cog = [self.guild], lambda name: cog
        return cog

    def inter(self, uid, **extra):
        """O comando da pessoa ``uid`` neste servidor, visto pelo bot que toca."""
        response = NS(is_done=lambda: False, defer=AsyncMock(), edit_message=AsyncMock())
        fields = dict(id=77, author=self.people[uid], guild_id=1, guild=self.guild, bot=self.bot, music_bot=self.bot)
        fields.update(music_guild=self.guild, channel=NS(id=3), channel_id=3, send=AsyncMock(), response=response)
        fields.update(data=NS(custom_id=""))
        return NS(**(fields | extra))

    def cog(self, mixin):
        """O mixin do cog de música com as mensagens gravadas em ``cog.said`` (a segunda linha de cada resposta)."""
        cog = mixin.__new__(mixin)
        cog.bot = NS(pool=self.pool, user=self.bot.user, music=self.bot.music, get_color=lambda *_: 0)
        cog.said = []

        async def say(inter, txt, emoji="", **_):
            cog.said.append(txt[1] if isinstance(txt, list) else txt)

        cog.interaction_message, cog.is_jukebox_channel = say, AsyncMock(return_value=False)
        return cog
