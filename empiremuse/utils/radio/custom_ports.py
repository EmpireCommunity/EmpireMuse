"""As portas reais da rádio PERSONALIZADA por estação (item 8, R5): Discord e Lavalink de UM bot reserva sorteando faixas de uma estação do servidor.

Herda o que a R1 já faz (conectar, painel, chat, desligar) e troca a fonte: em vez de uma playlist girando num relógio virtual, cada faixa é sorteada do pool da
estação (``custom_source``), resolvida como ``PartialTrack`` pelo MESMO caminho do autoplay e deixada na fila do player. A faixa seguinte já espera resolvida
enquanto a atual toca. O player de rádio nunca puxa autoplay (``playback_steps``): fila vazia é com o ``tick`` do runner, que sorteia de novo.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Optional

import disnake

from empiremuse.rules.radio import Radio
from empiremuse.rules.radio_shuffle import Track, track_key
from empiremuse.rules.radio_station import KIND_ARTISTS, KIND_PLAYLISTS, CustomStation
from empiremuse.utils.radio.custom_source import (
    REBUILD_BACKOFF_S,
    RETRY_AFTER_S,
    BlockedByOwner,
    BlockedStreak,
    CustomSession,
    Loaded,
    EmptyStation,
    NoPlayableTracks,
    StreakLimit,
    TransientResolve,
    load_pool,
)
from empiremuse.utils.radio.discord_ports import DiscordRadioPorts
from empiremuse.utils.radio.live_ports import PANEL_EDIT_INTERVAL_S as LIVE_PANEL_EDIT_INTERVAL_S
from empiremuse.utils.radio.panel import CustomView
from empiremuse.utils.radio.playlist_tracks import PlaylistsUnavailable, radio_playlist_tracks
from empiremuse.utils.radio.track_feed import FRESH_S, FeedUnavailable
from empiremuse.utils.render.slot import RenderBusy
from empiremuse.utils.track_blocklist import blocklist_of

if TYPE_CHECKING:
    from empiremuse.utils.client import BotPool

logger = logging.getLogger(__name__)

SOURCE_NAME = "last.fm"  # o ``PartialTrack`` por metadados: o nó o resolve pelos provedores de busca, como o autoplay
PANEL_BUSY_RETRIES = 2  # novas tentativas do visor com a vaga de render ocupada (como a rádio ao vivo)
PANEL_BUSY_RETRY_S = 5.0  # espera antes de cada nova tentativa
PANEL_EDIT_INTERVAL_S = LIVE_PANEL_EDIT_INTERVAL_S  # no máximo uma edição do painel por janela, como a rádio ao vivo


def _tag(partial: Any, track: Track) -> Any:
    """Etiqueta o ``partial`` com a faixa da rádio para a qual foi sorteado: o ``current`` do player e o cache sempre sabem de quem é."""
    partial.info.setdefault("extra", {})["radio_track"] = [track.artist, track.title]
    return partial


def radio_track_of(partial: Any) -> Optional[Track]:
    """A faixa da rádio etiquetada no ``partial`` (``None`` se não é de uma rádio personalizada)."""
    extra = (getattr(partial, "info", None) or {}).get("extra") or {}
    pair = extra.get("radio_track")
    return Track(str(pair[0]), str(pair[1])) if isinstance(pair, list | tuple) and len(pair) == 2 else None


class CustomRadioPorts(DiscordRadioPorts):
    def __init__(self, pool: BotPool, radio: Radio) -> None:
        super().__init__(pool, radio)
        self.station: Optional[CustomStation] = None
        self.session: Optional[CustomSession] = None
        self.unknown: tuple[str, ...] = ()
        self.current: Optional[Track] = None
        self.no_tracks = False
        self.searching = (
            False  # nas 5 falhas seguidas: o recuo de 20 s antes de reconstruir o pool ("procurando faixas…")
        )
        self._load_failed_expected = (
            False  # um TrackException já tratado: o LOAD_FAILED que vem atrás dele não conta de novo
        )
        self.renew_at = 0.0  # quando as listas de hits desta rádio vencem (relógio das portas)
        self._renew_task: asyncio.Task[None] | None = None
        self._stocking = asyncio.Lock()
        self._wake = (
            asyncio.Event()
        )  # editar ou trocar a estação acorda a espera de uma fonte quebrada (10 min) ou do recuo (20 s)
        self._panel_dirty = False  # um pedido de redesenho chegou durante a edição em curso
        self._panel_edited_at: Optional[float] = None  # a última edição do painel (relógio das portas)
        self.panel_sleep = (
            asyncio.sleep
        )  # a espera entre as tentativas do visor (injetável; não é o ``sleep`` do runner)

    def _configure_player(self, player: Any) -> None:
        player.loop = False  # cada faixa é sorteada pelo runner; a fila nunca dá a volta
        player.radio_custom = True

    # ------------------------------------------------------------------ a estação e o pool

    async def prepare(self) -> None:
        """Lê a estação (ela pode ter sido editada ou apagada), monta o pool e zera o sorteio. ``EmptyStation`` se não há faixa; a fonte (Deezer, Last.fm) fora sobe
        como erro de quem chama (o runner recua)."""
        hub = self.pool.radio
        station = await hub.stations.get(self.radio.guild_id, self.radio.source.get("station"))
        if station is None:
            raise RuntimeError("estação não existe mais")
        loaded = await load_pool(hub, station, self._playlist_tracks)
        self.station = station
        self.session = CustomSession(loaded.pool, hub.resolved, random.Random(), weights=loaded.weights)
        self.unknown = station.unknown
        await self._note_unknown(station, loaded)
        self.renew_at = self.now() + (FRESH_S if loaded.complete else RETRY_AFTER_S)
        self.no_tracks = False

    async def _note_unknown(self, station: CustomStation, loaded: Loaded) -> None:
        """Os artistas que ninguém conhece (os ⚠️). Com uma fonte fora não se sabe de todos: vale a última leitura completa. ``set_unknown`` compara com
        o banco de agora (não com a estação lida em ``prepare``) e só grava se mudou."""
        if not loaded.complete:
            return
        self.unknown = loaded.unknown
        if station.kind == KIND_ARTISTS:
            await self.pool.radio.stations.set_unknown(station.guild_id, station.id, self.unknown)

    async def _playlist_tracks(self, names: Sequence[str]) -> list[Track]:
        node = getattr(self._player(), "node", None)
        return await radio_playlist_tracks(self.pool, self._bot(), self._guild(), self._channel(), node, names)

    # ------------------------------------------------------------------ tocar

    async def _resolve(self, track: Track) -> Any | None:
        """A faixa como ``PartialTrack`` pronta para tocar, ou ``None`` se nenhum stream tocável. Primeiro o cache de faixas resolvidas (7 dias, vale depois
        de um reinício); só sem ele o nó busca (mesmo caminho do autoplay) e o resultado é guardado."""
        from empiremuse.utils.music.models import PartialTrack  # tarde: os modelos importam o cliente
        from empiremuse.utils.music.models.player_autoqueue import resolve_error

        player = self._player()
        if player is None:
            raise RuntimeError("sem player")
        cached = await self._from_cache(player, track)
        if cached is not None:
            return _tag(await self._allowed(player, cached), track)
        partial = PartialTrack(
            title=track.title,
            author=track.artist,
            duration=track.duration_ms,
            source_name=SOURCE_NAME,
            requester=self.radio.bot_id,
        )
        try:
            await player.resolve_track(partial)
        except Exception as error:  # noqa: BLE001 - uma faixa que não resolve é só a próxima sorteada: só o tipo vai ao log (R-12)
            logger.warning("Faixa da rádio não resolvida (%s)", type(error).__name__)
            raise TransientResolve from error
        if not partial.id:
            if resolve_error(partial):  # a busca falhou (nó, 429): a faixa não vai para o cache negativo
                raise TransientResolve
            return None
        await self.pool.radio.resolved.store(track, partial)
        return _tag(await self._allowed(player, partial), track)

    async def _allowed(self, player: Any, partial: Any) -> Any:
        if await blocklist_of(self.pool).refuses_sent(player.node, partial, partial.id):
            raise BlockedByOwner
        return partial

    async def candidate_swapped(self, partial: Any) -> None:
        """O nó recusou o candidato da faixa que tocava ("No playable stream") e ``resolve_track`` buscou outro (``partial`` com ``id`` novo) ou não achou.

        A chave do cache é a da faixa que FALHOU (a que vem etiquetada no ``partial``), nunca a do ``current`` das portas: o cache vale para todos os servidores.
        Achou: o candidato novo substitui a entrada guardada (uma entrada de 7 dias morta falharia uma vez a cada sorteio) e toca agora. Não achou: a faixa
        entra no cache negativo e a rádio passa à faixa adiantada (ou sorteia agora): nunca fica muda."""
        player = self._player()
        track, resolved = radio_track_of(partial), self.pool.radio.resolved
        if player is None or track is None:
            return
        if partial.id:
            await resolved.store(track, partial)
            player.queue.appendleft(partial)
            await player.process_next()
            return
        await self.track_failed(partial)

    async def candidate_dead(self, partial: Any) -> None:
        """Recusas demais: a entrada guardada desta faixa é apagada (volta a ser buscada do zero no próximo sorteio)."""
        track = radio_track_of(partial)
        if track is not None:
            await self.pool.radio.resolved.forget(track)

    def sync_current(self) -> None:
        """A faixa que toca é a do player (a adiantada também): o painel mostra ela, não a primeira que o ``play_next`` sorteou."""
        playing = radio_track_of(getattr(self._player(), "current", None))
        if playing is not None and (self.current is None or track_key(playing) != track_key(self.current)):
            self.current = playing
            self.refresh_panel()

    async def _from_cache(self, player: Any, track: Track) -> Any | None:
        """A faixa do cache de resolvidas, se o nó ainda decodifica o ``encoded`` guardado; senão a entrada é apagada e a busca segue."""
        from empiremuse.utils.music.models import PartialTrack

        cache = self.pool.radio.resolved
        entry = await cache.get(track)
        if entry is None:
            return None
        try:
            await player.node.build_track(entry["encoded"])
        except Exception as error:  # noqa: BLE001 - só o tipo vai ao log (R-12)
            logger.info("Faixa guardada sem decodificar (%s)", type(error).__name__)
            await cache.forget(track)
            return None
        partial = PartialTrack(
            title=track.title,
            author=track.artist,
            uri=str(entry.get("uri") or ""),
            duration=int(entry.get("length_ms") or 0),
            source_name=str(entry.get("source") or SOURCE_NAME),
            requester=self.radio.bot_id,
        )
        partial.id = partial.info["id"] = entry["encoded"]
        return partial

    async def play_next(self) -> None:
        """Sorteia, resolve e toca uma faixa NOVA agora (ligar, retomar, trocar de estação, pular a que falhou). Depois adianta a seguinte."""
        player = self._player()
        if player is None or self.session is None:
            raise RuntimeError("sem player ou sem estação")
        try:
            track, partial = await self._draw()
        except NoPlayableTracks:
            self._source_broken()
            raise
        self.no_tracks = False
        player.queue.clear()
        player.queue.append(partial)
        self.current = track
        await player.process_next()
        self.refresh_panel()
        await self._stock()

    def _source_broken(self) -> None:
        """Pool vazio, ou a fonte (Deezer, Last.fm) fora sem lista velha: a rádio segue ligada, o painel avisa e a próxima tentativa só vem em ``RETRY_AFTER_S``."""
        self.no_tracks = True
        self.retry_at = self.now() + RETRY_AFTER_S
        self.refresh_panel()

    async def _retry_broken_source(self) -> bool:
        """Chamado a cada passo com a fonte quebrada. ``False`` enquanto não chegou a hora (nenhum ``prepare``, nenhuma consulta ao Last.fm); chegada a hora,
        relê a estação e a fonte volta (``True``) ou segue quebrada por mais ``RETRY_AFTER_S``."""
        if self.now() < self.retry_at:
            return False
        try:
            await self.prepare()
        except EmptyStation, FeedUnavailable, PlaylistsUnavailable:
            self._source_broken()
            return False
        return True

    async def _draw(self, *, stocking: bool = False) -> tuple[Track, Any]:
        """Uma faixa tocável. A cada ``FAIL_STREAK_MAX`` falhas seguidas a rádio NÃO pausa: recua ``REBUILD_BACKOFF_S``, reconstrói o pool e segue.
        Só fonte quebrada (``NoPlayableTracks``) sobe. O recuo roda FORA do semáforo do adiantado."""
        while True:
            session = self.session
            if session is None:
                raise RuntimeError("sem estação")
            try:
                if stocking:
                    async with (
                        self.pool.radio.stock_slots
                    ):  # no máximo 2 adiantados ao mesmo tempo em todas as rádios do processo
                        return await session.next_playable(self._resolve)
                return await session.next_playable(self._resolve)
            except BlockedStreak:
                await self._rebuild(reload=False)
            except StreakLimit:
                await self._rebuild()

    async def _rebuild(self, *, reload: bool = True) -> None:
        """Recua, relê a estação e as listas (o cache de 24 h vale) e recomeça com histórico e sequência zerados; o pool que continua tendo faixas é a
        fonte boa. Pool vazio, ou a fonte (Deezer, Last.fm) fora sem lista velha, é fonte quebrada: ``NoPlayableTracks``.
        ``reload=False``: só recua, a menos que a estação tenha mudado na espera."""
        self.searching = True
        self.refresh_panel()
        try:
            await self.sleep(REBUILD_BACKOFF_S)
            if not reload and self.session is not None:
                return
            try:
                await self.prepare()
            except (EmptyStation, FeedUnavailable, PlaylistsUnavailable) as error:
                raise NoPlayableTracks from error
            if self.session is not None:
                self.session.rebuilt = True
        finally:
            self.searching = False
            self.refresh_panel()

    async def track_failed(self, partial: Any) -> None:
        """A faixa que tocava falhou (carga, ``TrackException``, ``LOAD_FAILED``, travou): cache negativo pela chave DELA e a próxima na hora (a adiantada, ou um
        sorteio agora). Nunca silêncio."""
        player = self._player()
        track = radio_track_of(partial)
        if player is None or self.session is None:
            return
        if track is not None:
            await self.session.failure(track)
        else:
            self.session.streak += 1
        if player.queue:
            await player.process_next()  # a faixa adiantada
            self.sync_current()
        else:
            await self.play_next()  # nada adiantado: sorteia agora

    def track_started(self) -> None:
        """Uma faixa da rádio começou a tocar: a sequência de falhas zera e o painel mostra a que toca."""
        if self.session is not None:
            self.session.streak = 0
        self.sync_current()

    def expect_load_failed(self) -> None:
        self._load_failed_expected = True

    def consume_load_failed(self) -> bool:
        """``True`` se este ``LOAD_FAILED`` é o eco de um ``TrackException`` já tratado (uma falha só conta uma vez)."""
        expected, self._load_failed_expected = self._load_failed_expected, False
        return expected

    async def _stock(self) -> None:
        """Deixa a próxima faixa resolvida na fila (uma por vez); sem estação ou com a fila cheia não faz nada."""
        player = self._player()
        if player is None or self.session is None or len(player.queue) >= 1:
            return
        async with self._stocking:
            if len(player.queue) >= 1:
                return
            try:
                _, partial = await self._draw(stocking=True)
            except NoPlayableTracks:
                self._source_broken()
                raise
            player.queue.append(partial)

    async def keep_playing(self) -> None:
        """Chamado a cada passo do runner enquanto toca: a fila seca ou o player parado (faixa acabou sem próxima) volta a tocar."""
        player = self._player()
        if player is None or self.session is None:
            return
        if self.no_tracks and not await self._retry_broken_source():
            return
        if getattr(player, "current", None) is None and not player.queue:
            await self.play_next()
        else:
            self.sync_current()  # a faixa seguinte começou sozinha: o painel acompanha
            await self._stock()
            self._renew_when_due()

    def _renew_when_due(self) -> None:
        """Uma rádio fica semanas no ar sem reler a estação: a cada ``FRESH_S`` o pool de gênero ou de artistas é trocado pelo de agora, para as paradas
        entrarem. Numa tarefa à parte: são ~20 requisições a 1/s, e o passo do runner segura o das outras rádios."""
        session, station = self.session, self.station
        if session is None or station is None or station.kind == KIND_PLAYLISTS or self.now() < self.renew_at:
            return
        if self._panel_closed:  # a rádio parou durante o passo (``_stock``): nada de releitura nova
            return
        if self._renew_task is not None and not self._renew_task.done():  # a anterior ainda lê: segue a referência dela
            return
        self.renew_at = self.now() + RETRY_AFTER_S
        self._renew_task = asyncio.get_running_loop().create_task(self._renew_hits(session, station))

    def radio_stopped(self) -> None:
        """A rádio parou de verdade: a releitura dos hits também para (cada lista gasta uma vez no balde de todas as rádios)."""
        super().radio_stopped()
        task, self._renew_task = self._renew_task, None
        if task is not None and not task.done():
            task.cancel()

    async def _renew_hits(self, session: CustomSession, station: CustomStation) -> None:
        """Troca o pool sem mexer no histórico (nada repete por isso). Com a fonte fora, segue o pool que tocava, e tenta de novo em ``RETRY_AFTER_S``."""
        try:
            loaded = await load_pool(self.pool.radio, station, self._playlist_tracks)
        except EmptyStation, FeedUnavailable:
            return
        except Exception as error:  # noqa: BLE001 - a rádio segue com o pool que tem; só o tipo vai ao log (R-12)
            logger.warning("Hits da rádio não renovados (%s)", type(error).__name__)
            return
        if self.session is not session:  # a estação mudou durante a leitura
            return
        session.pool, session.weights = loaded.pool, loaded.weights
        self.renew_at = self.now() + (FRESH_S if loaded.complete else RETRY_AFTER_S)
        try:
            await self._note_unknown(station, loaded)
        except Exception as error:  # noqa: BLE001 - só o aviso fica para depois
            logger.warning("Artistas desconhecidos da rádio não gravados (%s)", type(error).__name__)

    async def skip_track(self) -> None:
        """Botão "pular faixa": passa para a que já espera na fila (ou sorteia agora); o runner já limitou a 1 a cada 5 s."""
        player = self._player()
        if player is None or self.session is None:
            return
        if not player.queue:
            await self.play_next()
            return
        await player.process_next()
        self.sync_current()
        self.refresh_panel()
        await self._stock()

    async def sleep(self, seconds: float) -> None:
        """Dorme ``seconds``, ou menos se a estação for editada/trocada enquanto a fonte está quebrada ou em recuo (``apply_station``)."""
        try:
            await asyncio.wait_for(self._wake.wait(), seconds)
        except TimeoutError:
            pass
        self._wake.clear()

    def wake_retry(self) -> None:
        """O botão "reconectar" acorda a espera DESTAS portas (``_wake``), não a ``_retry_wake`` herdada, que o ``sleep`` daqui não escuta."""
        self._wake.set()

    async def apply_station(self, radio: Radio) -> None:
        """A estação da rádio mudou (``set_custom_station``): descarta o sorteio velho; a próxima partida relê a estação."""
        self.radio = radio
        self.retry_at = 0.0
        if self.no_tracks or self.searching:
            self._wake.set()  # a fonte estava quebrada ou em recuo: a estação nova tenta na hora, sem esperar os 10 min
        self.station, self.session, self.current, self.no_tracks = None, None, None, False
        self.refresh_panel()

    def durations_ms(self) -> list[int]:
        return []  # sem relógio virtual: a faixa é sorteada, não calculada pelo tempo

    async def play_virtual(self, index: int, position_ms: int) -> None:
        await (
            self.play_next()
        )  # o runner de estação nunca chama isto; se algo chamar, o resultado é o mesmo: uma faixa nova

    # ------------------------------------------------------------------ painel

    async def _panel_name(self, current: Radio) -> object:
        from empiremuse.utils.radio.custom_panel import station_label

        if self.station is None:
            return "—"
        tr = await self.pool.i18n.for_guild(self._guild())
        return station_label(self.station, tr, markdown=False)

    async def _custom_view(self) -> CustomView:
        from empiremuse.utils.radio.custom_panel import station_label

        station = self.station
        tr = await self.pool.i18n.for_guild(self._guild()) if station else None
        stations = await self.pool.radio.stations.list_for_guild(self.radio.guild_id) if station else []
        return CustomView(
            station=station_label(station, tr, markdown=False) if station else "—",
            artist=self.current.artist if self.current and not self.no_tracks else "",
            title=self.current.title if self.current and not self.no_tracks else "",
            no_tracks=self.no_tracks,
            searching=self.searching,
            has_list=len(stations) >= 2,
            credit=bool(station and station.kind == KIND_ARTISTS),
            unknown=self.unknown,
        )

    def refresh_panel(self) -> None:
        """Refaz o painel (faixa no ar, sem faixas) em segundo plano; no máximo uma edição por vez e uma por
        ``PANEL_EDIT_INTERVAL_S``: os pedidos da janela se juntam numa edição. O pedido que chega durante a edição em curso
        não se perde: ela edita de novo ao terminar."""
        if self._panel_closed:
            return
        self._panel_dirty = True
        if self._panel_task is not None and not self._panel_task.done():
            return
        self._panel_task = asyncio.get_running_loop().create_task(self._edit_panel_until_clean())

    async def _edit_panel_until_clean(self) -> None:
        """Edita enquanto houver pedido. Com a vaga de render ocupada, tenta de novo depois de ``PANEL_BUSY_RETRY_S``, até
        ``PANEL_BUSY_RETRIES`` vezes: o painel que nasceu sem o visor não espera a próxima faixa para ganhá-lo."""
        busy = 0
        while self._panel_dirty:
            if self._panel_edited_at is not None:
                wait = self._panel_edited_at + PANEL_EDIT_INTERVAL_S - self.now()
                if wait > 0:
                    await self.panel_sleep(wait)  # os pedidos que chegam na janela ficam nesta mesma edição
            self._panel_dirty = False
            try:
                await self._edit_panel_now()
            except RenderBusy:
                busy += 1
                logger.warning("Painel da rádio personalizada não editado (RenderBusy)")
                if busy > PANEL_BUSY_RETRIES:
                    return
                self._panel_dirty = True
                await self.panel_sleep(PANEL_BUSY_RETRY_S)
                continue
            busy = 0
            self._panel_edited_at = self.now()

    async def _edit_panel_now(self) -> None:
        bot, guild, channel = self._bot(), self._guild(), self._channel()
        current = await self.pool.radio.store.get(self.radio.id)
        if bot is None or guild is None or channel is None or current is None or not current.panel_message_id:
            return
        try:
            message = await channel.fetch_message(current.panel_message_id)
            payload = await self._panel_payload(bot, guild, current)
            await message.edit(allowed_mentions=disnake.AllowedMentions.none(), **self.edit_kwargs(payload))
        except RenderBusy:
            raise  # quem pediu tenta de novo (``_edit_panel_until_clean``)
        except Exception as error:  # noqa: BLE001 - o painel é conveniência: só o tipo vai ao log (R-12)
            logger.warning("Painel da rádio personalizada não editado (%s)", type(error).__name__)
