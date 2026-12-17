# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import datetime
from collections import deque
from itertools import cycle
from time import time
from typing import Any, Optional, Union, TYPE_CHECKING

import disnake

import empiremuse.wavelink as wavelink
from empiremuse.i18n.payload import fit_payload
from empiremuse.logs.webhook import minimal_embed, minimal_report_text
from empiremuse.rules.skip_vote import SongVotes
from empiremuse.rules.voice_status import DEFAULT_VOICE_TEMPLATE
from empiremuse.utils.music import v2
from empiremuse.utils.music.converters import time_format, md_link
from empiremuse.utils.music.live_mark import is_live
from empiremuse.utils.music.skin_utils import skin_converter
from empiremuse.utils.others import string_to_file
from empiremuse.utils.usage import usage_of

if TYPE_CHECKING:
    from empiremuse.utils.client import BotCore

from empiremuse.utils.music.models.tracks import (
    LavalinkTrack,
)
from empiremuse.utils.music.models.event_steps import resume_after_network_pause
from empiremuse.utils.music.models.player_filters import PlayerFiltersMixin
from empiremuse.utils.music.models.player_state import PlayerStateMixin
from empiremuse.utils.music.models.player_message import PlayerMessageMixin
from empiremuse.utils.music.models.player_voice import PlayerVoiceMixin
from empiremuse.utils.music.models.player_events import PlayerEventsMixin
from empiremuse.utils.music.models.player_autoqueue import PlayerAutoqueueMixin
from empiremuse.utils.music.models.player_playback import PlayerPlaybackMixin
from empiremuse.utils.music.private_call import skin_view


class LavalinkPlayer(
    PlayerFiltersMixin,
    PlayerStateMixin,
    PlayerMessageMixin,
    PlayerVoiceMixin,
    PlayerEventsMixin,
    PlayerAutoqueueMixin,
    PlayerPlaybackMixin,
    wavelink.Player,
):
    bot: BotCore

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.version = 1.1
        self.volume = 100
        self.guild: disnake.Guild = kwargs.pop("guild")
        # O tradutor do servidor (``player_lifecycle``/``player_resume`` o acertam pelo idioma gravado; ``apply_language`` o refaz).
        self.tr = self.bot.pool.i18n.for_locale(
            self.bot.pool.i18n.resolve(None, getattr(self.guild, "preferred_locale", None))
        )
        self.text_channel: Union[disnake.TextChannel, disnake.VoiceChannel, disnake.Thread] = kwargs.pop("channel")
        self.message: Optional[disnake.Message] = kwargs.pop("message", None)
        self.static: bool = kwargs.pop("static", False)
        self.skin: str = kwargs.pop("skin", None) or self.bot.pool.default_skin
        self.skin_static: str = kwargs.pop("skin_static", None) or self.bot.pool.default_static_skin
        self.custom_skin_data = kwargs.pop("custom_skin_data", {})
        self.custom_skin_static_data = kwargs.pop("custom_skin_static_data", {})
        self.queue: deque = deque()
        self.played: deque = deque(maxlen=20)
        self.queue_autoplay: deque = deque(maxlen=30)
        self.failed_tracks: deque = deque(maxlen=30)
        self.command_log_list = deque(maxlen=10)
        self.autoplay: bool = kwargs.pop("autoplay", False)
        self.nightcore: bool = False
        self.loop = False
        self.last_track: Optional[LavalinkTrack] = None
        self.locked: bool = False
        self.is_previows_music: bool = False
        self.interaction_cooldown: bool = False
        self.votes = SongVotes()  # a votação da música atual (``rules/skip_vote``)
        self.dj: set = set()
        # Modo rádio da Jukebox (T-434 J2a): só memória, nunca gravado. NUNCA ``radio_id`` (esse é o player da rádio 24 h, §0.1).
        self.radio_mode: Any = None  # ``jukebox_radio.RadioMode`` enquanto toca o ao vivo
        self.station: Any = None  # ``jukebox_station.ActiveStation`` com a estação da Jukebox ligada (J2b; nunca junto com ``radio_mode``)
        self.radio_vote: Any = None  # ``jukebox_radio.RadioVote``: uma votação aberta por player
        self.radio_lock = asyncio.Lock()  # toda transição, voto, expiração e queda rodam sob ele [m3]
        self.radio_epoch: int = 0  # muda a cada transição: voto e tentativa velhos se anulam
        self.radio_switched_at: Optional[float] = None  # a última troca de rádio (relógio do controlador) [s1]
        self.radio_vote_expired: dict[int, float] = {}  # autor -> quando a votação dele expirou [m5]
        self.player_creator: Optional[int] = kwargs.pop("player_creator", None)
        self.filters: dict = {}
        self.idle_task: Optional[asyncio.Task] = None
        self.members_timeout_task: Optional[asyncio.Task] = None
        self.reconnect_voice_channel_task: Optional[asyncio.Task] = None
        self.idle_endtime: Optional[datetime.datetime] = None
        self.idle_start_timestamp: Optional[int] = None
        self.hint_rate = self.bot.config["HINT_RATE"]
        self.command_log: str = ""
        self.command_log_emoji: str = ""
        self.is_closing: bool = False
        self.last_message_id: Optional[int] = kwargs.pop("last_message_id", None)
        self.keep_connected: bool = kwargs.pop("keep_connected", False)
        self.update: bool = False
        self.updating: bool = False
        self.auto_update: int = 0
        self.live_lyrics_enabled = False
        self.has_lyrics = False
        self.np_original_data = None
        self.lyric_task: Optional[asyncio.Task] = None
        self.listen_along_invite = kwargs.pop("listen_along_invite", "")
        self.message_updater_task: Optional[asyncio.Task] = None
        # limitar apenas para dj's e staff's
        self.restrict_mode = kwargs.pop("restrict_mode", False)
        self.ignore_np_once = False  # não invocar player controller em determinadas situações
        self.allowed_mentions = disnake.AllowedMentions(users=False, everyone=False, roles=False)
        self.uptime = kwargs.pop("uptime", None) or int(disnake.utils.utcnow().timestamp())
        # ativar/desativar modo controller (apenas para uso em skins)
        self.controller_mode = True
        self.mini_queue_feature = False
        self.mini_queue_enabled = False
        self.is_resuming = False
        self.is_purging = False
        self.auto_pause = False
        self.network_paused = False  # pausado por faixas seguidas abandonadas por falha de rede (V-142-2)
        self.network_abandon_streak = 0
        self.network_resume: Optional[tuple[Any, int]] = (
            None  # (faixa que espera, posição do seek feito na pausa por rede)
        )
        self._session_resuming = kwargs.pop("session_resuming", False)
        self._last_channel: Optional[disnake.VoiceChannel] = None
        self._last_channel_id: Optional[int] = None
        self._rpc_update_task: Optional[asyncio.Task] = None
        self._new_node_task: Optional[asyncio.Task] = None
        self._queue_updater_task: Optional[asyncio.Task] = None
        self.auto_skip_track_task: Optional[asyncio.Task] = None
        self.track_load_task: Optional[asyncio.Task] = None
        self.native_yt: bool = True
        self.stage_title_event = False
        self.stage_title_template: str = kwargs.pop("stage_title_template", None) or DEFAULT_VOICE_TEMPLATE
        self.last_stage_title = ""
        self.voice_status_permanent = (
            True  # cópia do permanente do servidor; o ``apply_permanent_voice_status`` a atualiza
        )
        self.voice_status_pending: asyncio.Task | None = None  # o envio guardado do throttle (ver ``player_voice``)

        self.channel_purged = False

        self.temp_embed: Optional[disnake.Embed] = None
        self.prefix_info = kwargs.pop("prefix", "")

        self.start_time = disnake.utils.utcnow()
        self.start_timestamp = self.start_time.timestamp()

        self.lastfm_artists = []

        self.event_queue = asyncio.Queue()

        self.extra_info = {}

        self.retry_setup_hints = False

        hint_platforms = ["youtube, soundcloud"]

        if (self.bot.spotify and not self.bot.spotify.disabled) or "spotify" in self.node.info["sourceManagers"]:
            hint_platforms.append("spotify")

        hint_platforms.append("deezer")

        # as dicas fixas são montadas em ``initial_hints`` a cada ``setup_hints``, no idioma de ``self.tr`` naquele momento
        self._hint_platforms = hint_platforms
        self._hint_lastfm = bool(self.bot.config["LASTFM_KEY"] and self.bot.config["LASTFM_SECRET"])
        try:
            self._extra_hints = list(kwargs.pop("extra_hints"))
        except Exception:
            self._extra_hints = []

        self.lastfm_users = {}

        self.hints: cycle = []
        self.current_hint: str = ""
        self.last_data: dict = {}
        # D10: se a última mensagem foi desenhada sem faixa, capa, quem pediu e última ação (``None`` = ainda não desenhada)
        self.details_hidden_rendered: Optional[bool] = None
        self.privacy_rerender_task: Optional[asyncio.Task] = None
        self.lyric_embed: Optional[disnake.Embed] = None
        self.event_queue_task = self.bot.loop.create_task(self.hook_events())
        self.check_skins()
        self.setup_features()
        self.setup_hints()

        self.bot.dispatch("player_create", player=self)

    @property
    def initial_hints(self) -> list[str]:
        """As dicas fixas no idioma de ``self.tr`` AGORA (o ``setup_hints`` as relê quando o idioma do servidor muda)."""
        prefix = str(self.prefix_info)
        hints = [
            self.tr("player.you_can_change_the_skin", prefix_info=prefix),
            self.tr("player.give_the_music_player_on", prefix_info=prefix),
            self.tr("player.you_can_set_the_automatic", prefix_info=prefix),
            self.tr("player.if_the_song_is_lagging", prefix_info=prefix),
        ]
        if self._hint_lastfm:
            hints.append(self.tr("player.you_can_link_a_last", prefix_info=prefix))
        if self._hint_platforms:
            platforms = self.tr("player.hint.platforms_join").join(self._hint_platforms)
            hints.append(self.tr("player.hint.integrations", platforms=platforms, prefix_info=prefix))
        hints.extend(self._extra_hints)
        return hints

    def __str__(self) -> str:
        return self.tr(
            "player.current_music_server_v", identifier=str(self.node.identifier), version=str(self.node.version)
        )

    def __repr__(self):
        return (
            f"<volume={self.volume} "
            f"current_position={time_format(self.position) if self.position else 'Idling'} "
            f'queue={len(self.queue)} loop={self.loop} EQ="{self.eq}" guild="{self.guild.name}" '
            f'node="{self.node.identifier}" keep_connected="{self.keep_connected}">'
        )

    @property
    def has_thread(self):
        try:
            if isinstance(self.message.channel.parent, disnake.ForumChannel):
                return
        except AttributeError:
            pass

        return (
            self.message and self.message.thread
        )  # and not (self.message.thread.locked or self.message.thread.archived)

    @property
    def controller_link(self):
        if self.controller_mode:
            try:
                return f" {md_link('🎛️', self.message.jump_url)}"
            except AttributeError:
                try:
                    return f" {md_link('#️⃣', self.text_channel.jump_url)}"
                except AttributeError:
                    pass
        return ""

    @property
    def position(self):
        if not self.current:
            return 0

        if not self.is_playing:
            return 0

        if self.paused and not self.auto_pause:
            return min(self.last_position, self.current.duration)

        difference = (time() * 1000) - self.last_update
        position = self.last_position + difference

        if position > self.current.duration:
            return 0

        return min(position, self.current.duration)

    async def update_state(self, state: dict) -> None:
        state = state["state"]

        if not self.auto_pause:
            self.last_position = state.get("position") or 0

        self.last_update = time() * 1000
        self.position_timestamp = state.get("time", 0)
        self.ping = state.get("ping", None)

    async def report_error(self, error: BaseException | wavelink.TrackException | None, code: str = ""):
        """Envia ao webhook de erro só o tipo da exceção (ou do evento de falha do nó) e o código; faixa, link, servidor e canal
        não saem do host."""
        cog = self.bot.get_cog("Music")

        if cog and cog.error_report_queue:
            error_kwargs = {"embed": minimal_embed("Falha de reprodução", code)}

            if error is not None:
                error_kwargs["file"] = string_to_file(minimal_report_text(error, code), "error_playback.txt")

            await cog.error_report_queue.put(error_kwargs)

    async def change_node(self, identifier: str = None) -> None:
        """Toda troca de nó passa aqui (``/change_node``, perda do nó, recuo do ``update_player``). A faixa ao vivo da Jukebox NUNCA é
        reenviada a outro nó: o codificado dela leva o endereço local do relay com a ficha (m1, R-8). Ela sai do player antes da troca e o
        controlador reabre o fluxo no nó LOCAL (2, 4 e 8 s), como numa queda."""
        live = is_live(self.current)
        if live:
            self.current = None
            self.current_encoded = None
        try:
            await super().change_node(identifier)
        finally:
            # também quando a troca falha: a faixa já saiu do player e a próxima tentativa não veria mais nada para avisar
            if live and (mode := getattr(self, "radio_mode", None)) is not None:
                self.bot.pool.radio.jukebox.on_stream_lost(self, mode)

    def radio_view_changed(self) -> None:
        """O gancho único do modo rádio (§1.5.1): algo que ``JukeboxRadio.view`` mostra mudou. Hoje só pede o redesenho do player; as skins
        da T-SKINS-1 ligam aqui o debounce delas."""
        self.update = True

    async def connect(self, channel_id: int, self_mute: bool = False, self_deaf: bool = False):
        await super().connect(channel_id, self_mute=self_mute, self_deaf=True)
        self._last_channel = self.bot.get_channel(channel_id)
        self._last_channel_id = channel_id

    @property
    def last_channel(self):
        try:
            return self.guild.me.voice.channel
        except AttributeError:
            return self._last_channel

    def setup_features(self):
        try:
            (
                self.bot.player_static_skins[self.skin_static] if self.static else self.bot.player_skins[self.skin]
            ).setup_features(self)
        except Exception:
            # linha temporária para resolver possíveis problemas com skins custom criadas por usuarios antes desse commit.
            self.auto_update = 0
            self.controller_mode = True

    def check_skins(self):
        if self.skin.startswith("> custom_skin: "):
            if self.skin[15:] not in self.custom_skin_data:
                self.skin = self.bot.pool.default_skin
        elif self.skin not in self.bot.pool.player_skins:
            self.skin = self.bot.pool.default_skin

        if self.skin_static.startswith("> custom_skin: "):
            if self.skin_static[15:] not in self.custom_skin_static_data:
                self.skin_static = self.bot.pool.default_static_skin
        elif self.skin_static not in self.bot.pool.player_static_skins:
            self.skin_static = self.bot.pool.default_static_skin

    def set_command_log(self, text="", emoji="", controller=False):
        if controller or not text:
            self.command_log = text
            self.command_log_emoji = emoji
        else:
            self.command_log_list.append(
                {"text": text, "emoji": emoji, "timestamp": disnake.utils.utcnow().timestamp()}
            )

    async def set_pause(self, pause: bool) -> None:
        if not pause and await resume_after_network_pause(self):
            # pausa por falha de rede (V-142-2): não há faixa no nó para despausar, a que esperava volta a tocar pela fila
            self.bot.dispatch("player_resume", player=self)
            return
        if not self.auto_pause and self.current and self.paused != pause:
            # congela a posição REAL: ``position`` pausada devolve ``last_position``, que só anda a cada ``playerUpdate`` do nó
            # (sem ele a pausa mostrava 0:00); ao retomar, o relógio recomeça de agora (não soma o tempo pausado)
            self.last_position = self.position
            self.last_update = time() * 1000
        await super().set_pause(pause)
        if usage := usage_of(self.bot):
            usage.playback_paused(self.bot, self.guild.id, pause)
        self.start_timestamp = (disnake.utils.utcnow() - datetime.timedelta(milliseconds=self.position)).timestamp()
        self.bot.dispatch("player_pause" if pause else "player_resume", player=self)

    def get_skin(self, disable=False):
        if not self.current:
            return

        view = skin_view(self)  # call privada: Clássicas e personalizadas veem a faixa mascarada

        if self.static:
            if self.skin_static.startswith("> custom_skin: "):
                data = skin_converter(
                    self.custom_skin_static_data[self.skin_static[15:]], player=view, guild=self.guild
                )
            else:
                data = self.bot.pool.player_static_skins[self.skin_static].load(view)

        else:
            if self.skin.startswith("> custom_skin: "):
                data = skin_converter(self.custom_skin_data[self.skin[15:]], player=view, guild=self.guild)
            else:
                data = self.bot.pool.player_skins[self.skin].load(view)

        data = fit_payload(data)

        if disable:
            data = self.get_skin()

            components = []

            for c in data.get("components", []):
                v2.disable_all(c)
                components.append(c)

            data["components"] = components

        return data

    async def destroy(self, *, force: bool = False, inter: disnake.MessageInteraction = None):
        if usage := usage_of(self.bot):
            usage.playback_ended(
                self.bot, self.guild.id, "STOPPED"
            )  # sem TrackEnd ao destruir: fecha o evento de reprodução
        self.bot.loop.create_task(self.process_destroy(force=force, inter=inter))
