# -*- coding: utf-8 -*-
"""Etapas de `LavalinkPlayer._process_next` (escolha, preparo e início da próxima faixa)."""

from __future__ import annotations

import asyncio
import datetime
from time import time
from typing import Union, TYPE_CHECKING

import disnake
from rapidfuzz import fuzz

from empiremuse.rules.skip_vote import SongVotes
from empiremuse.utils.db import DBModel
from empiremuse.utils.music.converters import fix_characters, md_link
from empiremuse.utils.music.live_mark import is_live
from empiremuse.utils.music.song_art import song_art
from empiremuse.utils.music.errors import (
    error_code_text,
    log_unexpected_error,
)
from empiremuse.utils.others import PlayerControls, string_to_file
from empiremuse.utils.track_blocklist import blocklist_of
from empiremuse.wavelink import TrackStart, TrackEnd

if TYPE_CHECKING:
    pass

from empiremuse.utils.music.models.tracks import (
    LavalinkPlaylist,
    LavalinkTrack,
    PartialTrack,
)
from empiremuse.utils.music.models.helpers import (
    TITLE_MATCH_THRESHOLD,
    exclude_tags,
    logger,
)


async def _pn_pre_checks(self, req):
    """Confere a conexão e prepara o player antes de escolher a próxima faixa."""
    await self.bot.wait_until_ready()

    if not self.is_connected:
        return True

    if not self.guild.me.voice:
        if self.last_channel:
            await self.connect(self.last_channel.id)
        else:
            return True

    if not self.channel_purged and self.static and self.text_channel:
        data = await self.bot.get_data(self.guild_id, db_name=DBModel.guilds)
        if data["player_controller"]["channel"] == str(self.text_channel.id):
            await self.channel_cleanup()
        else:
            self.channel_purged = True

    try:
        self.idle_task.cancel()
    except Exception:
        pass

    if not self.controller_mode and self.idle_task:
        await self.message.delete()

    self.idle_task = None
    return False


async def go_idle(self, *, start_paused=False) -> None:
    """Para o player e entra no modo ocioso (o ``IDLE_TIMEOUT`` de sempre), sem pedir autoplay. Player fechado: nada (m5). Sem música não
    há o que parar nem espera nenhuma: com o player vazio, começa o temporizador no mesmo passo."""
    if getattr(self, "is_closing", False):
        return
    if self.current is not None:
        load = getattr(self, "track_load_task", None)
        await self.stop()
        if getattr(self, "radio_mode", None) is not None or getattr(self, "is_closing", False):
            return  # uma rádio abriu (ou o player fechou) durante o ``stop``: o temporizador de ociosidade não pode derrubá-la depois
        if getattr(self, "track_load_task", None) is not load:
            return  # uma música começou a carregar nesse meio: o temporizador já não a alcançaria, e encerraria a sessão com ela tocando
    if self.queue:
        # entrou na fila enquanto a última parava ou o autoplay procurava: ninguém mais a começaria
        await self.process_next(start_paused=start_paused)
        return
    now = disnake.utils.utcnow()
    self.idle_start_timestamp = int(now.timestamp())
    self.idle_endtime = now + datetime.timedelta(seconds=self.bot.config["IDLE_TIMEOUT"])
    self.last_track = None
    self.votes = SongVotes()
    self.idle_task = self.bot.loop.create_task(self.idling_mode())
    self.bot.dispatch("player_queue_end", player=self)


AUTOQUEUE_FAILURE_WAIT_S = 60  # recuo do autoplay depois de uma busca de recomendações que falhou


def _taken_over(self) -> bool:
    """O player fechou, ou o modo rádio ou uma estação começou durante a busca de recomendações."""
    return (
        getattr(self, "is_closing", False)
        or getattr(self, "radio_mode", None) is not None
        or getattr(self, "station", None) is not None
    )


async def _pn_restart_after_takeover(self, req) -> bool:
    """A recomendação não toca por cima, e as sugestões que a busca guardou depois do descarte da transição também saem (G1). A
    busca segurava ``locked``, então o ``process_next`` da transição se perdeu: a escolha recomeça aqui (estação: sorteia; ao vivo
    na fila: toca; abrindo: espera)."""
    self.queue_autoplay.clear()
    return True if getattr(self, "is_closing", False) else await _pn_next_track(self, req)


async def _pn_next_track(self, req):
    """Escolhe a próxima faixa: fila, autoplay ou modo ocioso."""
    mode = getattr(self, "radio_mode", None)
    if mode is not None and mode.track is None:
        # modo rádio abrindo ou reconectando (rev. 3.3, achado M1): quem manda no player agora é o controlador; nada sai da fila
        return True
    try:
        track = self.queue.popleft()

    except Exception:
        if getattr(self, "radio_id", None) is not None:
            # Rádio (ao vivo ou personalizada) toca só o que o runner mandou: fila vazia NÃO puxa autoplay nem entra em modo ocioso (o autoplay buscaria
            # recomendações no YouTube e afins). Quem decide o que tocar de novo é o runner.
            await self.stop()
            return True
        if mode is not None:
            # Modo rádio da Jukebox (T-434 §2.2): em R não há "próxima faixa". ⏭ (ou a fila que acabou) encerra o ao vivo e o player fica
            # ocioso, sem autoplay nem sugestão. O controlador só sai se o modo ainda é o que o player viu (rev. 3.3).
            if await self.bot.pool.radio.jukebox.release(self, mode):
                await go_idle(self)
            return True
        drawn = None
        if (active := getattr(self, "station", None)) is not None:
            # estação da Jukebox (J2b, §0.3): com a fila vazia ela vem ANTES do autoplay. Acabou (S → M): segue o de sempre. Outra transição
            # tomou o player no meio (R abrindo, outra estação): nada segue daqui, quem manda é ela (a cerca de epoch da J2a)
            from empiremuse.utils.radio.jukebox_station import StationNext

            outcome, station_track = await self.bot.pool.radio.jukebox.next_station_track(self, active)
            if outcome is StationNext.TRACK:
                if not self.queue:
                    req.track = station_track
                    return False
                # um pedido entrou durante o sorteio: ele vem antes (e passa pelas guardas comuns abaixo); a faixa da estação não toca
                self.bot.pool.radio.jukebox.station_track_unused(self, station_track)
                drawn = self.queue.popleft()
            elif outcome is StationNext.SUPERSEDED:
                return True
        if drawn is not None:
            track = drawn
        else:
            try:
                track = None

                if (self.autoplay or self.keep_connected) and not getattr(req, "skip_autoplay", False):
                    try:
                        track = await self.get_autoqueue_tracks()
                    except Exception:
                        logger.exception("Falha em _pn_next_track")
                        if _taken_over(self):
                            # a busca falhou, mas uma transição tomou o player no meio: ela não espera o recuo de 60 s do autoplay
                            return await _pn_restart_after_takeover(self, req)
                        self.locked = False
                        await asyncio.sleep(AUTOQUEUE_FAILURE_WAIT_S)
                        if not self.current and (self.autoplay or self.keep_connected):
                            await self.process_next(start_paused=req.start_paused)
                        return True
                    if _taken_over(self):
                        return await _pn_restart_after_takeover(self, req)
                    if self.queue:  # um pedido entrou durante a escolha: ele vem antes, e a recomendação sai
                        self.drop_suggestion()
                        return await _pn_next_track(self, req)

                if not track:
                    await go_idle(self, start_paused=req.start_paused)
                    return True

            except Exception:
                logger.exception("Falha em _pn_next_track")
                track = None

    if not track:
        await self.process_next(start_paused=req.start_paused)
        return True

    if is_live(track) and (mode is None or track is not mode.track):
        # uma faixa ao vivo velha (a ficha dela já foi revogada) nunca toca de novo nem volta à fila [m1]
        await self.process_next(start_paused=req.start_paused)
        return True

    if mode is not None and track is not mode.track:
        # uma música entrou no lugar do ao vivo (⏮, pular para, pedido que passou pela porta): o modo rádio acaba aqui, sem deixar token vivo
        if not await self.bot.pool.radio.jukebox.release(self, mode) and getattr(self, "radio_mode", None) is not None:
            return True  # outra rádio abriu enquanto esperava o lock: a música do modo antigo não toca por cima dela

    req.track = track
    return False


BLOCKED_IN_A_ROW_MAX = 5  # recomendações bloqueadas seguidas até o autoplay parar, como se não tivesse achado nada


async def _pn_blocked(self, req, *, resolved=False) -> bool:
    """A faixa bloqueada pelo dono sai aqui, antes de tocar, e a vez passa à próxima. Ela já saiu da fila e não volta (nem ao histórico), então
    uma fila ou repetição só com bloqueadas acaba como uma vazia. ``resolved``: confere o áudio achado, com o id da faixa pedida já aceito."""
    track, blocklist = req.track, blocklist_of(self.bot.pool)
    if resolved:
        if not await blocklist.refuses_sent(self.node, track, req.encoded_track or track.id):
            return False
    elif not blocklist.refuses(track):
        return False
    logger.info("Música bloqueada não tocada (servidor %s)", self.guild_id)
    if getattr(self, "station", None) is not None:
        self.bot.pool.radio.jukebox.station_track_failed(self, track)
    skip_autoplay = req.skip_autoplay
    if track.autoplay:
        self.blocked_in_a_row = getattr(self, "blocked_in_a_row", 0) + 1
        if self.blocked_in_a_row >= BLOCKED_IN_A_ROW_MAX:
            self.blocked_in_a_row, skip_autoplay = 0, True
    self.locked = False
    await self.process_next(
        inter=req.inter, force_np=req.force_np, skip_autoplay=skip_autoplay, start_paused=req.start_paused
    )
    return True


async def _pn_sources(self, req):
    """Resolve faixas parciais e fontes que o nó não suporta."""
    error_code = req.error_code
    track = req.track

    if track.info["sourceName"] not in self.node.info["sourceManagers"] and not isinstance(track, PartialTrack):
        track.id = ""

    if isinstance(track, PartialTrack) and track.info["sourceName"] != "youtube":
        if not track.id:
            try:
                await self.resolve_track(track)
            except Exception as e:
                error_code = log_unexpected_error(logger, e, f"resolução da faixa parcial {track.uri}")
                try:
                    await self.text_channel.send(
                        embed=disnake.Embed(
                            description=self.tr(
                                "legacy.playback.process_problem",
                                link=md_link(track.title, track.uri, code=False),
                                code=error_code_text(error_code, self.tr),
                            ),
                            color=self.bot.get_color(),
                        )
                    )
                except Exception:
                    logger.exception("Falha em _pn_sources")

                self.locked = False
                self.native_yt = True

                await self.process_next(start_paused=req.start_paused)
                return True

            if not track.id:
                try:
                    await self.text_channel.send(
                        embed=disnake.Embed(
                            description=self.tr(
                                "legacy.playback.unavailable_skip", link=md_link(track.title, track.uri, code=False)
                            ),
                            color=self.bot.get_color(),
                        ),
                        delete_after=10,
                    )
                except Exception:
                    logger.exception("Falha em _pn_sources")

                await asyncio.sleep(10)

                self.locked = False

                await self.process_next(start_paused=req.start_paused)
                return True

    req.error_code = error_code
    return False


async def _pn_native(self, req):
    """Prepara a reprodução nativa do YouTube e a busca alternativa."""
    encoded_track = req.encoded_track
    track = req.track

    if is_live(track):
        return False  # a faixa ao vivo nunca entra na chave do cache de resolução (o ``track.id`` tem a ficha do relay) [m1, S5]

    if not self.native_yt or not self.node.prefer_youtube_native_playback:
        cache_key = f"{track.info['sourceName']}:id:{track.identifier or track.id or track.ytid}"

        partial_data = self.bot.pool.partial_track_cache.get(cache_key)

        if track.info["sourceName"] == "youtube" or (partial_data and partial_data[0].info["sourceName"] == "youtube"):
            if track.is_stream or track.duration > 480000:
                if not self.native_yt:
                    self.played.append(track)
                    self.locked = False
                    self.native_yt = True
                    await self.process_next(start_paused=req.start_paused)
                    return True

                try:
                    encoded_track = partial_data[0].id
                except Exception:
                    pass

            else:
                tracks = []

                exceptions: list[Exception] = []

                if not partial_data:
                    for provider in self.node.search_providers:
                        if provider in ("ytsearch", "ytmsearch"):
                            continue

                        if track.author.endswith(" - topic"):
                            query = f"{provider}:{track.title} - {track.author[:-8]}"
                        else:
                            query = f"{provider}:{track.title}"

                        tracks = self.bot.pool.partial_track_cache.get(query)

                        if not tracks:
                            try:
                                tracks = await self.node.get_tracks(
                                    query, track_cls=LavalinkTrack, playlist_cls=LavalinkPlaylist
                                )
                            except Exception as e:
                                exceptions.append(e)
                                await asyncio.sleep(1)
                                continue

                            try:
                                tracks = tracks.tracks
                            except AttributeError:
                                pass

                            self.bot.pool.partial_track_cache[query] = tracks

                        if not any(i in track.title.lower() for i in exclude_tags):
                            final_result = []
                            for t in tracks:
                                if not any((i in t.title.lower()) for i in exclude_tags):
                                    final_result.append(t)
                            tracks = final_result or tracks

                        min_duration = track.duration - 7000
                        max_duration = track.duration + 7000

                        final_result = []

                        for t in tracks:
                            if (
                                t.is_stream
                                or not min_duration < t.duration < max_duration
                                or fuzz.token_set_ratio(t.title, track.title) < TITLE_MATCH_THRESHOLD
                            ):
                                continue
                            final_result.append(t)

                        if not final_result:
                            tracks = []
                            continue

                        tracks = final_result
                        break

                else:
                    tracks = partial_data

                if not tracks:
                    if not self.native_yt:
                        if exceptions:
                            logger.warning(
                                "Faixa sem resultado em outras plataformas (%s)",
                                ", ".join(type(e).__name__ for e in exceptions),
                            )
                            logger.debug("Exceções ao resolver a faixa: %r", exceptions)
                        self.played.append(track)
                        self.set_command_log(
                            emoji="⚠️",
                            text=f"A música {md_link(track.title[:15], track.uri)} será pulada devido a falta de resultado "
                            "em outras plataformas de música.",
                            controller=True,
                        )
                        await asyncio.sleep(3)
                        self.locked = False
                        self.native_yt = True
                        await self.process_next(start_paused=req.start_paused)
                        return True

                else:
                    alt_track = tracks[0]
                    encoded_track = alt_track.id
                    self.bot.pool.partial_track_cache[cache_key] = [alt_track]
                    self.set_command_log(
                        emoji="▶️",
                        text=f"Tocando música obtida via metadados: {md_link(alt_track.title, alt_track.uri, limit=20)} `| Por: {fix_characters(alt_track.author, 15)}`",
                        controller=True,
                    )
                    self.native_yt = True

    req.encoded_track = encoded_track
    return False


async def _pn_encoded(self, req):
    """Garante o identificador codificado da faixa."""
    encoded_track = req.encoded_track
    track = req.track

    if not encoded_track and not track.id:
        await self.resolve_track(track)

        if not track.id:
            try:
                await self.text_channel.send(
                    embed=disnake.Embed(
                        description=self.tr(
                            "legacy.playback.unavailable_skip", link=md_link(track.title, track.uri, code=False)
                        ),
                        color=self.bot.get_color(),
                    ),
                    delete_after=10,
                )
            except Exception:
                logger.exception("Falha em _pn_encoded")

            await asyncio.sleep(10)

            self.locked = False

            await self.process_next(start_paused=req.start_paused)
            return True
    return False


async def _pn_start(self, req):
    """Atualiza o estado do player, toca a faixa e atualiza a mensagem."""
    encoded_track = req.encoded_track
    force_np = req.force_np
    inter = req.inter
    start_position = req.start_position
    track = req.track

    self.last_track = track
    self.blocked_in_a_row = 0

    self.is_previows_music = False

    self.locked = False

    if track.is_stream:
        start_position = 0

    self.current = track
    self.started_by = asyncio.current_task()
    self.last_update = 0
    self.last_position = start_position
    self.position_timestamp = 0
    self.paused = False
    self.network_paused = False  # qualquer faixa que começa (retomar, pular) encerra a pausa por falha de rede
    self.network_resume = None

    self.process_hint()

    self.start_time = disnake.utils.utcnow()
    self.start_timestamp = self.start_time.timestamp()

    if self.auto_pause:
        self.last_update = time() * 1000
        self.current = track
        self.current_encoded = None
        self.sent_from = None  # o início e o fim da faixa são simulados: o nó não recebe nada
        self.start_auto_skip()
        self.bot.loop.create_task(self.node.on_event(TrackStart({"track": track, "player": self, "node": self.node})))
        self.set_command_log(
            emoji="🪫",
            text="O player está no modo **[economia de recursos]** (esse modo será desativado automaticamente quando "
            f"um membro entrar no canal <#{self.channel_id}>).",
            controller=True,
        )
    else:
        if getattr(self, "station", None) is not None:
            # ANTES do envio: um evento de falha rápida pode chegar durante o ``await`` do ``play``. É o encoded que vai ao Lavalink (no
            # caminho alternativo, o de outra plataforma), o mesmo que ``play`` calcula: é ele que volta nos eventos da faixa da estação
            self.bot.pool.radio.jukebox.station_track_sent(self, track, encoded_track or track.id)
        await self.play(track, start=start_position, temp_id=encoded_track)
        if req.start_paused:
            await self.set_pause(True)

    self.song_started(track)

    # TODO: rever essa parte caso adicione função de ativar track loops em músicas da fila
    if self.loop != "current" or force_np or (not self.controller_mode and self.current.track_loops == 0):
        if start_position:
            await asyncio.sleep(1)

        await song_art().fill(track)
        await self.invoke_np(
            interaction=inter,
            force=True if (self.static or not self.loop or not self.is_last_message()) else False,
            rpc_update=True,
        )

    req.start_position = start_position
