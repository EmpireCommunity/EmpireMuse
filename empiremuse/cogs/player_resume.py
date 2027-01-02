# -*- coding: utf-8 -*-

# nota: este sistema é totalmente experimental.
import asyncio
import logging
import time
from collections.abc import Coroutine
from contextlib import suppress
from functools import partial
from typing import Any, Optional, Union
from weakref import WeakValueDictionary

import disnake
from disnake.ext import commands

from empiremuse.utils.owner_gate import admin_owner_only
from empiremuse.logs.context import guild_extra
from empiremuse.rules.bot_tokens import is_radio_only_identifier
from empiremuse.rules.radio import radio_id
from empiremuse.rules.skins import is_chosen, resumed_skin, saved_player_skins
from empiremuse.rules.voice_status import resolve_voice_status
from empiremuse.serialization.schema import SchemaError
from empiremuse.utils.client import BotCore
from empiremuse.utils.data_cipher import DecryptFailed
from empiremuse.utils.db import DBModel
from empiremuse.utils.erasure import settle_boot_erasures
from empiremuse.utils.jukebox_panel import fetch_panel_message
from empiremuse.utils.music.live_mark import is_live, without_live
from empiremuse.utils.music.checks import can_connect, can_send_message
from empiremuse.utils.music.errors import PoolException
from empiremuse.utils.music.filters import AudioFilter
from empiremuse.utils.music import session_store
from empiremuse.utils.music.models import LavalinkPlayer
from empiremuse.utils.music.models.next_song import FORGOTTEN
from empiremuse.utils.music.models.player_voice import schedule_permanent_voice_status
from empiremuse.utils.others import send_idle_embed, CustomContext
from empiremuse.utils.sealed_files import finish_in_thread
from empiremuse.utils.track_blocklist import blocklist_of


logger = logging.getLogger("empiremuse.player")

SESSION_WAIT_S = (
    10  # quanto o fim do player espera o apagamento da sessão; além disso, ele segue na fila sem segurar o player
)
_session_tasks: set[asyncio.Task] = set()


SESSION_TRACK_LISTS = ("queue", "played", "queue_autoplay", "failed_tracks")  # as listas de faixas da sessão gravada


def session_lock(pool: Any, bot_id: int, guild_id: int) -> asyncio.Lock:
    """A vez de gravar, apagar ou marcar a sessão deste servidor: uma por vez, na ordem em que foram pedidas. As vezes moram no pool: a
    recarga do cog executa este módulo de novo e não pode abrir outra vez enquanto uma gravação antiga segura a sua."""
    locks = vars(pool).setdefault("session_locks", WeakValueDictionary())  # (bot, servidor)
    return locks.setdefault((bot_id, guild_id), asyncio.Lock())


def _forget_requester(data: dict, user_id: int) -> bool:
    """Marca ``FORGOTTEN`` nas faixas da sessão gravada pedidas por ``user_id``; verdadeiro se marcou alguma."""
    changed = False
    for key in SESSION_TRACK_LISTS:
        for info in data.get(key) or ():
            extra = info.get("extra")
            if isinstance(extra, dict) and extra.get("requester") == user_id and not extra.get(FORGOTTEN):
                extra[FORGOTTEN] = True
                changed = True
    return changed


def _requesters(data: dict) -> set[int]:
    """Quem pediu as faixas da sessão gravada."""
    return {
        extra["requester"]
        for key in SESSION_TRACK_LISTS
        for info in data.get(key) or ()
        if isinstance(extra := info.get("extra"), dict) and isinstance(extra.get("requester"), int)
    }


async def forget_in_local_sessions(pool: Any, bot_id: int, user_id: int) -> int:
    """O apagamento nos arquivos de sessão de um bot, esteja ele no pool ou não (S-59, S-63): as faixas da pessoa ganham a marca no JSON e na
    ``.bak``, também quando só a ``.bak`` as tem (S-64). Cada servidor é marcado na vez da sessão, relido ali: uma gravação em curso termina
    antes e nada dela se perde. Devolve quantas cópias marcou; um servidor que falha não para os outros, e a falha levanta no fim."""
    loop = asyncio.get_running_loop()

    def change(data: dict) -> bool:
        return _forget_requester(data, user_id)

    marked = 0
    failure: Optional[Exception] = None
    for guild_id in await loop.run_in_executor(None, session_store.stored_guild_ids, bot_id):
        async with session_lock(pool, bot_id, guild_id):
            try:
                marked += await finish_in_thread(session_store.mark_local_session, bot_id, guild_id, change)
            except (OSError, DecryptFailed, SchemaError) as error:
                failure = error
    if failure is not None:
        raise failure
    return marked


async def forget_in_mongo_sessions(bot: Any, user_id: int) -> int:
    """O apagamento na cópia do MongoDB das sessões do bot, também nas que a subida não retomou (a próxima subida é outro processo, sem
    sepultura). Cada servidor é marcado na vez da sessão, relido ali. Devolve quantas cópias marcou; falha levanta."""
    bot_id = bot.user.id
    mongo = bot.pool.mongo_database
    sessions = await session_store.read_mongo_sessions(mongo, str(bot_id))
    marked = 0
    for guild_id in sorted({data["_id"] for data in sessions if _forget_requester(data, user_id)}):

        def change(data: dict) -> bool:
            return _forget_requester(data, user_id)

        async with session_lock(bot.pool, bot_id, guild_id):
            marked += await session_store.mark_mongo_session(mongo, str(bot_id), guild_id, change)
    return marked


def _resume_done(pool: Any, _task: asyncio.Future) -> None:
    """A retomada de um player acabou (ou falhou, ou foi cancelada antes de começar): talvez a última da subida."""
    pool.erasure_tombstones.resume_ended()
    settle_boot_erasures(pool)


def _log_dropped_write(waiting: asyncio.Future, guild_id: int, task: asyncio.Task) -> None:
    """A gravação falhou depois de quem a esperava desistir (S-66): ninguém mais recebe a falha, então o tipo dela vai ao log."""
    if task.cancelled():
        return
    error = task.exception()
    if error is not None and waiting.cancelled():
        logger.warning(
            "Sessão do player: gravação ou apagamento falhou sem ninguém esperando (servidor %s, motivo %s)",
            guild_id,
            type(error).__name__,
            extra=guild_extra(guild_id),
        )


def _custom_definition(session_data: object, saved: object, choice: object) -> dict:
    """As definições de skin personalizada da retomada: as da sessão e, se o servidor escolheu hoje outra personalizada, a definição
    dela (do global); sem a definição ``check_skins`` trocaria a escolha pela padrão."""
    data = dict(session_data) if isinstance(session_data, dict) else {}
    if isinstance(choice, str) and choice.startswith("> custom_skin: "):
        name = choice[15:]
        if name not in data and isinstance(saved, dict) and isinstance(saved.get(name), dict):
            data[name] = saved[name]  # só o formato atual (um texto do formato antigo não vira skin)
    return data


class PlayerSession(commands.Cog):
    def __init__(self, bot: BotCore):
        self.bot = bot

        if not hasattr(bot, "player_resumed"):
            bot.player_resumed = False

        if not hasattr(bot, "player_resuming"):
            bot.player_resuming = False

        if not hasattr(bot, "players_resumed"):
            bot.players_resumed = {}

        self.resume_task = bot.loop.create_task(self.resume_players())

    @commands.Cog.listener()
    async def on_player_destroy(self, player: LavalinkPlayer):
        try:
            player.queue_updater_task.cancel()
        except Exception:
            pass

        await self.delete_data(player)

    @commands.Cog.listener()
    async def on_player_dj_list(self, player: LavalinkPlayer):
        """``/add_dj`` ou ``/remove_dj``: salva já, sem esperar o intervalo."""
        await self.save_info(player)

    @commands.Cog.listener("on_wavelink_track_end")
    async def track_end(self, player: LavalinkPlayer, *args, **kwargs):
        if len(player.queue) > 0:
            return

        await self.save_info(player)

    @admin_owner_only()
    @commands.command(
        hidden=True, description="Salvar informações dos players na database instantaneamente.", aliases=["svplayers"]
    )
    async def saveplayers(self, ctx: CustomContext):
        await ctx.defer()

        player_count = 0

        for bot in self.bot.pool.get_all_bots():
            for player in bot.music.players.values():
                try:
                    await player.process_save_queue()
                    player_count += 1
                except Exception:
                    continue

        txt = (
            f"As informações dos players atuais foram salvos com sucesso ({player_count})!"
            if player_count
            else "Não há player ativo..."
        )
        await ctx.send(txt)

    async def queue_updater_task(self, player: LavalinkPlayer):
        while True:
            if self.bot.config["PLAYER_SESSIONS_MONGODB"] and self.bot.config["MONGO"]:
                await asyncio.sleep(self.bot.config["PLAYER_INFO_BACKUP_INTERVAL_MONGO"])
            else:
                await asyncio.sleep(self.bot.config["PLAYER_INFO_BACKUP_INTERVAL"])

            try:
                await self.save_info(player)
            except Exception:
                logger.exception("Falha em queue_updater_task", extra=guild_extra(getattr(player, "guild_id", None)))

    def _session_lock(self, guild_id: int) -> asyncio.Lock:
        """A vez de gravar ou apagar a sessão deste servidor: uma por vez, na ordem em que foram pedidas."""
        return session_lock(self.bot.pool, self.bot.user.id, guild_id)

    @staticmethod
    def _own_task(work: Coroutine[Any, Any, None], guild_id: int) -> asyncio.Future:
        """``work`` numa tarefa própria: cancelar quem espera não para a gravação, e a vez só passa quando ela termina."""
        task = asyncio.create_task(work)
        _session_tasks.add(task)
        task.add_done_callback(_session_tasks.discard)
        waiting = asyncio.shield(task)
        task.add_done_callback(partial(_log_dropped_write, waiting, guild_id))
        return waiting

    async def save_info(self, player: LavalinkPlayer):
        if getattr(player, "radio_id", None) is not None:
            return  # rádio (item 8): quem a retoma é o gerenciador de rádios; a sessão a traria de volta como um player comum, controlável pela Jukebox
        await self._own_task(self._save_in_turn(player), player.guild.id)

    async def _save_in_turn(self, player: LavalinkPlayer):
        async with self._session_lock(player.guild.id):
            if not player.guild.me.voice or player.is_closing:
                return
            await self._save_now(player)

    async def _save_now(self, player: LavalinkPlayer):
        try:
            message_id = player.message.id
        except Exception:
            message_id = None

        try:
            text_channel_id = player.text_channel.id
        except Exception:
            text_channel_id = None
            message_id = None

        tracks = []
        played = []
        autoqueue = []
        failed_tracks = []
        # modo rádio da Jukebox [m1]: o ao vivo nunca é gravado (``track.id`` carrega o endereço local do relay com o token) e o modo rádio não
        # volta numa retomada; a sessão sai como a de um player ocioso
        live = getattr(player, "radio_mode", None) is not None or is_live(player.current)

        if player.current and not live:
            player.current.info["id"] = player.current.id
            if player.current.playlist_name:
                player.current.info["playlist"] = {
                    "name": player.current.playlist_name,
                    "url": player.current.playlist_url,
                }
                try:
                    player.current.info["playlist"]["thumb"] = player.current.playlist.thumb
                except Exception:
                    pass
            tracks.append(player.current.info)

        # a faixa ao vivo é marcada nela mesma: fica fora mesmo depois que o modo rádio acabou (⏮, pedido de DJ em R) [m1]
        for t in without_live(player.queue):
            t.info["id"] = t.id
            if t.playlist:
                t.info["playlist"] = {"name": t.playlist_name, "url": t.playlist_url}
            tracks.append(t.info)

        for t in without_live(player.played):
            t.info["id"] = t.id
            if t.playlist:
                t.info["playlist"] = {"name": t.playlist_name, "url": t.playlist_url}
            played.append(t.info)

        for t in without_live(player.queue_autoplay):
            t.info["id"] = t.id
            autoqueue.append(t.info)

        for t in without_live(player.failed_tracks):
            t.info["id"] = t.id
            if t.playlist:
                t.info["playlist"] = {"name": t.playlist_name, "url": t.playlist_url}
            failed_tracks.append(t.info)

        try:
            vc_id = player.guild.me.voice.channel.id
        except AttributeError:
            vc_id = player.last_channel.id

        data = {
            "_id": player.guild.id,
            "version": getattr(player, "version", 1),
            "volume": player.volume,
            "nightcore": player.nightcore,
            "position": player.position,
            "voice_channel": vc_id,
            "dj": player.dj,
            "named_dj": player.named_dj,
            "player_creator": player.player_creator,
            "static": player.static,
            "paused": player.paused and not player.auto_pause,
            "text_channel_id": text_channel_id,
            "message_id": message_id,
            "keep_connected": player.keep_connected,
            "loop": player.loop,
            "autoplay": player.autoplay,
            "stage_title_event": player.stage_title_event,
            "stage_title_template": player.stage_title_template,
            "skin": player.skin,
            "skin_static": player.skin_static,
            "skin_chosen": True,  # 2.3: a skin da sessão é a que o player usava (``rules/skins.is_chosen``)
            "skin_static_chosen": True,
            "custom_skin_data": {},
            "custom_skin_static_data": {},
            "uptime": player.uptime,
            "restrict_mode": player.restrict_mode,
            "mini_queue_enabled": player.mini_queue_enabled,
            "listen_along_invite": player.listen_along_invite,
            "queue": tracks,
            "played": played,
            "queue_autoplay": autoqueue,
            "failed_tracks": failed_tracks,
            "prefix_info": player.prefix_info,
            "time": disnake.utils.utcnow(),
            "lastfm_artists": [],  # sem uso; fica para a versão anterior ler a sessão
            "start_timestamp": player.start_timestamp,
        }

        try:
            data["last_voice_channel_id"] = player._last_channel_id
        except AttributeError:
            player._last_channel_id = vc_id
            data["last_voice_channel_id"] = vc_id

        with suppress(AttributeError):
            data["live_lyrics_status"] = player.live_lyrics_enabled
        if live:
            data["position"] = 0
            # a retomada fica ociosa, como no fim da rádio (o ``autoplay`` segue como preferência)
            data["radio_session"] = True
        else:
            with suppress(AttributeError):
                data["current_encoded"] = player.current_encoded
        with suppress(AttributeError):
            data["command_log_list"] = player.command_log_list

        if player.static:
            if player.skin_static.startswith("> custom_skin: "):
                custom_skin = player.skin_static[15:]
                data["custom_skin_static_data"] = {custom_skin: player.custom_skin_static_data[custom_skin]}

        elif player.skin.startswith("> custom_skin: "):
            custom_skin = player.skin[15:]
            data["custom_skin_data"] = {custom_skin: player.custom_skin_data[custom_skin]}

        try:
            await self.save_session(player, data=data)
        except Exception:
            logger.exception("Falha em save_info", extra=guild_extra(getattr(player, "guild_id", None)))

    async def _radio_owns_session(self, data: dict) -> tuple[bool, bool]:
        """``(pular, esquecer)``: a sessão de música NUNCA ressuscita uma rádio. Rádio volta só do gerenciador de rádios (ligada e no canal de agora); uma
        sessão antiga dela (desligada ou em outro canal) traria um player fantasma que colide com a rádio de verdade.

        Pula (e esquece) a sessão de bot só-rádio; a de bot que tem uma rádio ligada neste servidor; e a que parece de rádio (``keep_connected``) num servidor
        onde este bot tem uma rádio, ligada ou não. Sem resposta do banco de rádios pula, mas não esquece: na próxima subida decide."""
        hub = getattr(getattr(self.bot, "pool", None), "radio", None)
        if hub is None:
            return False, False
        if is_radio_only_identifier(getattr(self.bot, "identifier", None)):
            return True, True
        try:
            guild_id = int(data["_id"])
            radio = await hub.store.get(radio_id(self.bot.user.id, guild_id))
        except KeyError, TypeError, ValueError:
            return False, False
        except Exception as error:  # noqa: BLE001 - banco de rádios fora: não dá para saber, então não retoma agora
            logger.warning("Sessão não retomada: rádios indisponíveis (%s)", type(error).__name__)
            return True, False
        if radio is None:
            return False, False
        looks_like_radio = bool(data.get("keep_connected"))
        if radio.enabled or looks_like_radio:
            logger.info(
                "Sessão de música de uma rádio ignorada (%s)",
                "ligada" if radio.enabled else "antiga",
                extra=guild_extra(guild_id),
            )
            return True, True
        return False, False

    async def resume_players(self):
        if self.bot.player_resuming:
            return
        try:
            try:
                self.bot.player_resuming = True

                await self.bot.wait_until_ready()

                while not self.bot.bot_ready:
                    await asyncio.sleep(3)

            except Exception:
                logger.exception("Falha em resume_players")
                self.bot.player_resuming = False
                return

            try:
                mongo_sessions = await self.get_player_sessions_mongo()
                local_sessions = await self.get_player_sessions_local()

                data_list = {}

                if self.bot.config["PLAYER_SESSIONS_MONGODB"] and self.bot.config["MONGO"]:
                    for d in local_sessions:
                        data_list[d["_id"]] = d
                        logger.debug(
                            "Migrando dados de sessões do server: %s | DB Local -> Mongo",
                            d["_id"],
                            extra=guild_extra(d["_id"]),
                        )
                        await self._migrate(d, self.save_session_mongo, self._delete_local_async)
                    for d in mongo_sessions:
                        data_list[d["_id"]] = d

                else:
                    for d in mongo_sessions:
                        data_list[d["_id"]] = d
                        logger.debug(
                            "Migrando dados de sessões do server: %s | Mongo -> DB Local",
                            d["_id"],
                            extra=guild_extra(d["_id"]),
                        )
                        await self._migrate(
                            d, self.save_session_local, self.delete_data_mongo if self.bot.config["MONGO"] else None
                        )
                    for d in local_sessions:
                        data_list[d["_id"]] = d

                mongo_sessions.clear()
                local_sessions.clear()

                hints = self.bot.config["EXTRA_HINTS"].split("||")

                for data in data_list.values():
                    skip, forget = await self._radio_owns_session(data)
                    if skip:
                        if forget:
                            await self.delete_data(int(data["_id"]))  # a sessão velha de uma rádio não volta nunca mais
                        continue
                    try:
                        self.bot.players_resumed[data["_id"]]
                    except KeyError:
                        self.bot.pool.erasure_tombstones.resume_started()
                        task = self.bot.loop.create_task(self.resume_player(data, hints=hints))
                        task.add_done_callback(
                            partial(_resume_done, self.bot.pool)
                        )  # também na falha e no cancelamento
                        self.bot.players_resumed[data["_id"]] = task
                        await asyncio.sleep(1)

            except Exception:
                logger.exception("Falha ao retomar players")
        finally:  # também na falha e no cancelamento: os ids apagados na subida só saem quando todo bot acabou
            self.bot.player_resumed = True
            settle_boot_erasures(self.bot.pool)

    async def _migrate(self, data: dict, save, delete) -> None:
        """A migração de uma sessão, numa tarefa própria: cancelar a subida não solta a vez antes de a escrita terminar."""
        await self._own_task(self._migrate_in_turn(data, save, delete), data["_id"])

    async def _migrate_in_turn(self, data: dict, save, delete) -> None:
        """Copia a sessão lida para o outro armazenamento e apaga a origem, na vez da sessão (S-62). A cópia em memória pode ser de antes
        de um apagamento: as faixas de quem foi apagado ganham a marca antes de gravar. Um apagamento que chega durante a gravação pode não
        ter achado nenhuma das duas cópias, então a marca é conferida de novo antes de apagar a origem (S-65). Gravação que falhou não
        apaga a origem."""
        guild_id = data["_id"]
        async with self._session_lock(guild_id):
            self._mark_erased(data)
            if not await save(guild_id, data):
                return
            if self._mark_erased(data) and not await save(guild_id, data):
                return
            if delete is not None:
                await delete(guild_id)

    def _mark_erased(self, data: dict) -> bool:
        """Marca as faixas de quem foi apagado; verdadeiro se marcou alguma que ainda não tinha a marca."""
        tombstones = self.bot.pool.erasure_tombstones
        erased = [requester for requester in _requesters(data) if tombstones.erased_for_resume(requester)]
        return any([_forget_requester(data, requester) for requester in erased])

    async def _delete_local_async(self, id_: int) -> None:
        self.delete_data_local(id_)

    async def update_player(
        self,
        player: LavalinkPlayer,
        voice_channel: Union[disnake.VoiceChannel, disnake.StageChannel],
        pause: bool,
        position: int,
        has_members=None,
        *,
        radio_session=False,
    ):
        if not player.current:
            try:
                player.current = player.queue.popleft()
            except IndexError:
                pass

            if not player.current and player.autoplay and not radio_session:
                try:
                    player.current = await player.get_autoqueue_tracks()
                    position = 0
                except Exception:
                    logger.exception("Falha em update_player", extra=guild_extra(getattr(player, "guild_id", None)))

        data = {
            "volume": player.volume,
            "filters": player.filters,
        }

        await player.connect(voice_channel.id)
        await self.voice_check(voice_channel, position)

        try:
            track_id = player.current_encoded or player.current.id
        except Exception:
            track_id = None

        # a única música que vai ao nó sem passar pelo ``process_next``: a bloqueada sai daqui, e ele escolhe a próxima
        if player.current and await blocklist_of(player.bot.pool).refuses_sent(player.node, player.current, track_id):
            player.current, track_id, position = None, None, 0

        if track_id and has_members:
            data.update(
                {
                    "encodedTrack": track_id,
                    "position": position,
                    "paused": pause,
                }
            )
            # o nó recebe a faixa desta posição, pausada ou não; ``paused`` em memória segue o nó, e a pausa não conta como ouvida
            player.sent_from, player.paused = position, bool(pause)
            await player.node.update_player(player.guild.id, data=data)
            if player.current is not None:
                player.song_resumed(player.current)
        else:
            await player.node.update_player(player.guild.id, data=data)
            if player.current:
                player.queue.appendleft(player.current)
            await player.process_next(
                start_position=position, skip_autoplay=radio_session, start_paused=bool(pause and has_members)
            )

    async def voice_check(self, voice_channel: Union[disnake.VoiceChannel, disnake.StageChannel], position: int = 0):
        wait_counter = 30

        guild = voice_channel.guild

        while wait_counter > 1:
            if not guild.me.voice:
                wait_counter -= 1
                await asyncio.sleep(1)
                continue
            try:
                player = self.bot.music.players[voice_channel.guild.id]
                player._last_channel = voice_channel
                if player.node.version > 3:
                    player.last_position = position
            except KeyError:
                pass
            break

        if not wait_counter:
            logger.warning("Player ignorado devido a demora para conectar no canal de voz.", extra={"guild": guild.id})
            return

        if isinstance(voice_channel, disnake.StageChannel) and voice_channel.permissions_for(guild.me).mute_members:
            while not guild.me.voice:
                await asyncio.sleep(1)

            await asyncio.sleep(3)

            try:
                await guild.me.edit(suppress=False)
            except Exception as e:
                logger.warning("Falha ao falar no palco do servidor: %s", type(e).__name__, extra={"guild": guild.id})

    async def _guild_channel(self, guild: disnake.Guild, channel_id, *, fetch: bool = False):
        """O canal ``channel_id`` SE for do servidor ``guild``; canal de outro servidor (ou sem servidor) vira ``None``."""
        try:
            channel_id = int(channel_id)
            channel = self.bot.get_channel(channel_id)

            if channel is None and fetch:
                channel = await self.bot.fetch_channel(channel_id)
        except disnake.HTTPException, TypeError, ValueError:
            return None

        if channel is not None and getattr(getattr(channel, "guild", None), "id", None) != guild.id:
            logger.warning("Canal da sessão ignorado por não ser do servidor da sessão: servidor %s", guild.id)
            return None

        return channel

    @staticmethod
    def _to_id(value):
        try:
            return int(value)
        except TypeError, ValueError:
            return None

    async def resume_player(self, data: dict, hints: list = None):
        if hints is None:
            hints = []

        voice_channel = None

        try:
            guild = self.bot.get_guild(data["_id"])

            db_date = data.get("time")

            if not db_date or (not guild and (disnake.utils.utcnow() - db_date).total_seconds() > 172800):
                logger.debug("Limpando informações do player: %s", data["_id"], extra=guild_extra(data["_id"]))
                await self.delete_data(data["_id"])
                return

            if not guild:
                logger.debug(
                    "Player ignorado: %s | Servidor inexistente...", data["_id"], extra=guild_extra(data["_id"])
                )
                return

            try:
                player = self.bot.music.players[int(data["_id"])]
                started = True
            except KeyError:
                message = None
                started = False

                guild_data = await self.bot.get_data(guild.id, db_name=DBModel.guilds)

                voice_channel = await self._guild_channel(guild, data["voice_channel"])

                text_channel = None

                controller = guild_data["player_controller"]

                if controller["channel"]:
                    text_channel = await self._guild_channel(guild, controller["channel"], fetch=True)

                    if text_channel:
                        data["message_id"] = self._to_id(controller["message_id"])

                if not text_channel and data["text_channel_id"]:
                    text_channel = await self._guild_channel(guild, data["text_channel_id"], fetch=True)

                    if not text_channel:
                        data["message_id"] = None

                if not text_channel:
                    data["static"] = False
                    text_channel = voice_channel
                    data["message_id"] = None

                if text_channel:
                    if isinstance(text_channel, disnake.Thread):
                        if (
                            not text_channel.parent.permissions_for(guild.me).send_messages_in_threads
                            or not text_channel.permissions_for(guild.me).read_messages
                        ):
                            text_channel = None

                        elif text_channel.locked:
                            if not text_channel.parent.permissions_for(guild.me).manage_threads:
                                text_channel = None
                                message = None
                            else:
                                await text_channel.edit(archived=False, locked=False)

                        elif text_channel.archived:
                            if text_channel.owner_id == self.bot.user.id:
                                await text_channel.edit(archived=False)
                            else:
                                await text_channel.send("Desarquivando o tópico.", delete_after=2)

                    if text_channel:
                        try:
                            can_send_message(text_channel, self.bot.user)
                        except Exception:
                            logger.debug(
                                "Controller ignorado (falta de permissão) [canal: %s]",
                                text_channel.id,
                                extra={"guild": guild.id},
                            )
                            text_channel = None
                        else:
                            if data["message_id"]:
                                try:
                                    message = await text_channel.fetch_message(data["message_id"])
                                except disnake.NotFound, disnake.Forbidden:
                                    pass

                if data.get("static") and text_channel and controller["channel"]:
                    # sessão estática do canal único: a mensagem é a do painel, vista pelo bot do painel (o autor); só ele a edita
                    try:
                        panel_message = await fetch_panel_message(self.bot.pool, guild.id)
                    except Exception:
                        panel_message = None
                    if panel_message is not None:
                        message = panel_message

                message_without_thread = None

                if text_channel and not message and text_channel.permissions_for(guild.me).read_message_history:
                    try:
                        async for msg in text_channel.history(limit=100):
                            if msg.author.id != self.bot.user.id:
                                continue

                            if msg.reference:
                                continue

                            if msg.thread:
                                message = msg
                                break

                            if message_without_thread:
                                continue

                            message_without_thread = msg

                    except Exception as e:
                        logger.warning(
                            "Falha ao obter a mensagem do controller na retomada: servidor %s, motivo %s",
                            guild.id,
                            type(e).__name__,
                        )

                if not voice_channel or not voice_channel.permissions_for(guild.me).connect:
                    if data["voice_channel"] != (vc_id := data.get("last_voice_channel_id", data["voice_channel"])):
                        voice_channel = await self._guild_channel(guild, vc_id)

                if not voice_channel:
                    logger.debug("Player ignorado: o canal de voz não existe...", extra={"guild": guild.id})
                    try:
                        msg = "Player finalizado pois o canal de voz não existe ou foi deletado."
                        if not data["skin_static"]:
                            await text_channel.send(
                                embed=disnake.Embed(description=msg, color=self.bot.get_color(guild.me))
                            )
                        else:
                            if isinstance(text_channel, disnake.ForumChannel):
                                cog = self.bot.get_cog("Music")
                                if cog:
                                    await cog.reset_controller_db(guild.id, guild_data)
                                logger.debug(
                                    "Controller resetado por config de canal inválido (canal %s, %s)",
                                    text_channel.id,
                                    type(text_channel).__name__,
                                    extra={"guild": guild.id},
                                )
                                return
                            await send_idle_embed(text_channel, bot=self.bot, text=msg)
                    except Exception:
                        logger.exception("Falha em resume_player", extra={"guild": guild.id})
                    if (disnake.utils.utcnow() - data.get("time", disnake.utils.utcnow())).total_seconds() > 172800:
                        await self.delete_data(guild.id)
                    return

                try:
                    can_connect(voice_channel, guild=guild, bot=self.bot)
                except Exception as e:
                    logger.warning("Player ignorado: %s", type(e).__name__, extra={"guild": guild.id})
                    try:
                        msg = f"O player foi finalizado devido a falta da permissão de conectar no canal {voice_channel.mention}."
                        if not data["skin_static"]:
                            await text_channel.send(
                                embed=disnake.Embed(description=msg, color=self.bot.get_color(guild.me))
                            )
                        else:
                            await send_idle_embed(text_channel, bot=self.bot, text=msg)
                    except Exception:
                        logger.exception("Falha em resume_player", extra={"guild": guild.id})
                    if isinstance(e, PoolException):
                        await self.delete_data(guild.id)
                    return

                while True:
                    node = self.bot.music.get_best_node()

                    if not node:
                        try:
                            node = await self.bot.wait_for("wavelink_node_ready", timeout=5)
                        except asyncio.TimeoutError:
                            continue

                    break

                try:
                    try:
                        global_skins = await self.bot.get_global_data(guild.id, db_name=DBModel.guilds)
                    except Exception:  # noqa: BLE001 - sem o global, vale a skin do servidor/sessão: a retomada não para
                        logger.exception("Falha ao ler as skins globais na retomada", extra={"guild": guild.id})
                        global_skins = {}
                    current_skin, current_static = saved_player_skins(controller, global_skins)
                    custom_data = _custom_definition(
                        data.get("custom_skin_data"), global_skins.get("custom_skins"), current_skin
                    )
                    custom_static_data = _custom_definition(
                        data.get("custom_skin_static_data"), global_skins.get("custom_skins_static"), current_static
                    )
                    player: LavalinkPlayer = self.bot.music.get_player(
                        node_id=node.identifier,
                        guild_id=guild.id,
                        cls=LavalinkPlayer,
                        guild=guild,
                        channel=text_channel,
                        message=message or message_without_thread,
                        last_message_id=data["message_id"],
                        # Q1: a skin salva na sessão passa pela mesma regra (``rules/skins.jukebox_choice``); ``None`` = o
                        # padrão, que o próprio player aplica
                        skin=resumed_skin(data["skin"], is_chosen(data, "skin"), current_skin),
                        skin_static=resumed_skin(data["skin_static"], is_chosen(data, "skin_static"), current_static),
                        player_creator=data["player_creator"],
                        autoplay=data.get("autoplay", False),
                        static=data["static"],
                        custom_skin_data=custom_data,
                        custom_skin_static_data=custom_static_data,
                        extra_hints=hints,
                        uptime=data.get("uptime"),
                        stage_title_template=data.get("stage_title_template"),
                        restrict_mode=data["restrict_mode"],
                        prefix=data["prefix_info"],
                        session_resuming=True,
                    )
                    player.tr = await self.bot.pool.i18n.for_guild(guild)
                    player.setup_hints()
                    player.process_hint()
                except Exception:
                    logger.exception("Falha ao criar player", extra={"guild": guild.id})
                    if (
                        not data.get("autoplay")
                        and (disnake.utils.utcnow() - data.get("time", disnake.utils.utcnow())).total_seconds() > 172800
                    ):
                        await self.delete_data(guild.id)
                    return

                player.extra_info = {}
                # (``_voice_state`` fica como o construtor do player o deixa, um dicionário vazio: o evento de voz do connect
                # chama ``.update`` nele, e um ``None`` aqui deixava a faixa retomada parada em 0:00)
                player.current_encoded = data.get("current_encoded")
                player.live_lyrics_enabled = data.get("live_lyrics_status", False)
                player.mini_queue_enabled = data.get("mini_queue_enabled")
                if isinstance(voice_channel, disnake.StageChannel) and voice_channel.id == data["voice_channel"]:
                    # Palco gravado e retomado no mesmo palco: o permanente nunca vai ao palco, então o flag salvo só está ligado por
                    # sessão de palco (2.1.1). Restaura-o com o modelo da sessão, sem ler o global nem agendar a aplicação.
                    player.stage_title_event = data.get("stage_title_event", False)
                else:
                    # O reinício é uma saída do canal: a sessão volta ao permanente do servidor (o flag e o modelo salvos não valem).
                    # Agendado como tarefa do player, com jitter, para a retomada de muitas sessões não estourar o limite do bot.
                    # Falha de leitura fecha: o padrão ligado (D1) vale para quem nunca salvou, não para quem não deu para ler; um erro
                    # de banco passageiro não pode sobrepor o desligado do dono. Fica sem status até o próximo entrar/mover.
                    # O modal/painel pode salvar e agendar a aplicação deste player enquanto a leitura espera: se houve um
                    # agendamento, o valor lido é velho e a retomada não sobrepõe o do modal. Compara a geração, não a tarefa:
                    # o cancelamento (desligar a sessão, mover o bot) devolve a tarefa a ``None`` e esconderia o save (V-145-6).
                    generation_before_read = getattr(player, "voice_status_generation", 0)
                    try:
                        global_data = await self.bot.get_global_data(guild.id, db_name=DBModel.guilds)
                    except Exception:
                        logger.exception("Falha ao ler o status permanente do canal", extra=guild_extra(guild.id))
                    else:
                        if getattr(player, "voice_status_generation", 0) == generation_before_read:
                            schedule_permanent_voice_status(player, resolve_voice_status(global_data), jitter=True)
                player.listen_along_invite = data.pop("listen_along_invite", "")
                player.command_log_list.extend(data.pop("command_log_list", []))

                if start_timestamp := data.get("start_timestamp"):
                    player.start_timestamp = start_timestamp

                player.dj = set(data["dj"])
                player.named_dj = set(data.get("named_dj") or ())
                player.loop = data["loop"]

                player.volume = int(data["volume"])

                player.nightcore = data.get("nightcore")

                if player.nightcore:
                    player.filters.update(AudioFilter.timescale(pitch=1.2, speed=1.1).filter)

                if node.version == 3:
                    if player.filters:
                        await player.update_filters()

                    await player.connect(voice_channel.id)
                    if player.volume != 100:
                        # o volume volta como volume do player, nunca como filtro: um filtro ficaria multiplicando o próximo
                        # ``set_volume`` e, com 0 (silenciar), deixaria a call muda para sempre
                        await player.set_volume(player.volume)

                    await self.voice_check(voice_channel)

            radio_session = bool(data.get("radio_session"))
            self._restore_tracks(player, data, radio_session=radio_session)

            if player.controller_mode is False:
                try:
                    await player.message.delete()
                    player.message = None
                except Exception:
                    pass

            if started:
                player.set_command_log(text="Os dados do player foram restaurados com sucessos!", emoji="🔰")
                player.update = True
                await player.end_session_resume()  # a marca de apagamento da retomada vai à sessão já (S-61)

            else:
                self._refill_kept_connected(player, radio_session=radio_session)

                player.set_command_log(text="O player foi restaurado com sucesso!", emoji="🔰")

                player._last_channel = voice_channel

                try:
                    check = any(
                        m for m in voice_channel.members if not m.bot or not (m.voice.deaf or m.voice.self_deaf)
                    )
                except Exception:
                    check = None

                if not check:
                    player.auto_pause = True

                try:
                    pause = data.get("paused") and check

                    start_position = int(float(data.get("position", 0))) if player.queue else 0

                    await self._start_resumed(
                        player,
                        voice_channel,
                        pause,
                        start_position,
                        check,
                        radio_session=radio_session,
                    )

                except Exception:
                    logger.exception("Falha na reprodução da música ao retomar o player", extra={"guild": guild.id})
                    return
                finally:
                    await player.end_session_resume()  # também na falha: senão o player ficaria "retomando" para sempre

            logger.debug("Player retomado - servidor de música: %s", player.node.identifier, extra={"guild": guild.id})

        except Exception:
            logger.exception("Falha crítica ao retomar players")

    def _restore_tracks(self, player, data: dict, *, radio_session: bool) -> None:
        """Fila, histórico, fila do autoplay e faixas que falharam da sessão gravada. Na sessão gravada no modo rádio da Jukebox as que falharam
        voltam para ``failed_tracks``, não para a fila: elas são de antes da rádio, e a retomada fica ociosa (Crivo, revisão 4 do PR 270)."""
        tracks, playlists = self.bot.pool.process_track_cls(data["queue"])
        player.queue.extend(tracks)
        played_tracks, playlists = self.bot.pool.process_track_cls(data["played"], playlists)
        player.played.extend(played_tracks)
        queue_autoplay_tracks, playlists = self.bot.pool.process_track_cls(data.get("queue_autoplay", []))
        player.queue_autoplay.extend(queue_autoplay_tracks[:1])  # a versão anterior guardava a lista inteira
        failed_tracks, playlists = self.bot.pool.process_track_cls(data.get("failed_tracks", []), playlists)
        (player.failed_tracks if radio_session else player.queue).extend(failed_tracks)
        # apagado desde a subida ou com sepultura viva: o que a sessão gravada trouxe dele sai marcado, e a sessão é gravada quando a
        # retomada acaba (S-56, S-57)
        tombstones = self.bot.pool.erasure_tombstones
        restored = (*tracks, *played_tracks, *queue_autoplay_tracks, *failed_tracks)
        for track in restored:  # só o que voltou da sessão: um pedido feito depois do apagamento continua contando
            if isinstance(track.requester, int) and tombstones.erased_for_resume(track.requester):
                track.info.setdefault("extra", {})[FORGOTTEN] = True
                player._erasure_unsaved = True
        player.rebuild_taste(played_tracks)

    @staticmethod
    def _refill_kept_connected(player, *, radio_session: bool) -> None:
        """``keep_connected`` com a fila vazia: as que falharam e depois o histórico voltam para a fila. Nunca numa sessão gravada no modo rádio: o
        histórico é de antes da rádio, e a retomada fica ociosa."""
        if radio_session:
            return
        if player.keep_connected and not player.queue and not player.queue_autoplay:
            if player.failed_tracks:
                player.queue.extend(reversed(player.failed_tracks))
                player.failed_tracks.clear()
            if not player.queue:
                player.queue.extend(player.played)
                player.played.clear()

    async def _start_resumed(self, player, voice_channel, pause, start_position: int, check, *, radio_session: bool):
        """Volta a tocar o player retomado. A sessão gravada no modo rádio da Jukebox fica ociosa: nem a fila vazia nem o ``keep_connected`` chamam o
        autoplay (a rádio não volta, e uma recomendação no lugar dela tocaria sem ninguém pedir). As duas preferências são mantidas."""
        if player.node.version > 3:
            await self.update_player(
                player=player,
                voice_channel=voice_channel,
                pause=pause,
                position=start_position,
                has_members=check,
                radio_session=radio_session,
            )
        else:
            await player.process_next(
                start_position=start_position, skip_autoplay=radio_session, start_paused=bool(pause)
            )
        if player.node.version > 3:
            await player.invoke_np()

    def _uses_mongo(self) -> bool:
        return bool(self.bot.config["PLAYER_SESSIONS_MONGODB"] and self.bot.config["MONGO"])

    async def get_player_sessions_mongo(self):
        if not self.bot.config["MONGO"] or self.bot.pool.mongo_database is None:
            return []

        return await session_store.read_mongo_sessions(self.bot.pool.mongo_database, str(self.bot.user.id))

    async def get_player_sessions_local(self):
        return await asyncio.get_running_loop().run_in_executor(
            None, session_store.read_local_sessions, self.bot.user.id
        )

    async def _in_thread(self, id_: Union[int, str], data: dict, function, *leading):
        """Roda ``function`` (validação e codificação pesadas) numa thread com a cópia dos dados tirada aqui, no laço.

        Devolve o resultado, ou ``None`` (com aviso só com o servidor e o motivo) se os dados não valem.
        """
        try:
            copy_of_data = session_store.snapshot(data)
            return await asyncio.get_running_loop().run_in_executor(None, function, *leading, copy_of_data)
        except SchemaError as error:
            logger.warning(
                "Sessão não salva (dados incompatíveis): servidor %s, motivo %s",
                id_,
                error.code,
                extra=guild_extra(id_),
            )
            return None

    async def save_session_mongo(self, id_: Union[int, str], data: dict) -> bool:
        """Grava a sessão no MongoDB; falso se os dados não valem (falha do banco levanta)."""
        document = await self._in_thread(id_, data, session_store.encode_for_mongo)
        if document is None:
            return False

        await self.bot.pool.mongo_database.update_data(
            id_=str(id_),
            data=document,
            collection=session_store.NEW_COLLECTION,
            db_name=str(self.bot.user.id),
        )
        return True

    async def save_session_local(self, id_: Union[int, str], data: dict) -> bool:
        """Grava a sessão no disco; falso se os dados não valem ou o arquivo não foi gravado."""
        try:
            return bool(await self._in_thread(id_, data, session_store.encode_for_disk, self.bot.user.id, id_))
        except OSError as error:
            logger.warning(
                "Sessão não salva (falha ao gravar): servidor %s, motivo %s",
                id_,
                type(error).__name__,
                extra=guild_extra(id_),
            )
            return False

    async def save_session(self, player: LavalinkPlayer, data: dict):
        try:
            player = player.bot.music.players[player.guild.id]
        except Exception:
            try:
                player.queue_updater_task.cancel()
            except Exception:
                pass
            return

        try:
            if self.bot.config["PLAYER_SESSIONS_MONGODB"] and self.bot.config["MONGO"]:
                await self.save_session_mongo(player.guild.id, data)
            else:
                await self.save_session_local(player.guild.id, data)

        except asyncio.CancelledError as e:
            logger.debug("Salvamento cancelado: %s", type(e).__name__)

    async def delete_data_mongo(self, id_: Union[LavalinkPlayer, int]):
        await session_store.delete_mongo_session(self.bot.pool.mongo_database, str(self.bot.user.id), id_)

    def delete_data_local(self, id_: Union[LavalinkPlayer, int]):
        session_store.delete_local_session(self.bot.user.id, id_)

    async def delete_data(self, player: Union[LavalinkPlayer, int]):
        try:
            guild_id = player.guild.id
        except AttributeError:
            guild_id = int(player)

        try:
            await asyncio.wait_for(self._own_task(self._delete_in_turn(guild_id), guild_id), SESSION_WAIT_S)
        except asyncio.TimeoutError:
            logger.warning("Sessão ainda não apagada: espera a gravação em curso", extra=guild_extra(guild_id))

    async def _delete_in_turn(self, guild_id: int):
        async with self._session_lock(guild_id):
            if self._uses_mongo():
                await self.delete_data_mongo(guild_id)
            else:
                self.delete_data_local(guild_id)

    def cog_unload(self):
        try:
            self.resume_task.cancel()
        except Exception:
            pass

        for guild_id in list(self.bot.players_resumed):
            try:
                self.bot.players_resumed[guild_id].cancel()
            except Exception:
                pass
            try:
                del self.bot.players_resumed[guild_id]
            except KeyError:
                continue


def setup(bot: BotCore):
    bot.add_cog(PlayerSession(bot))
