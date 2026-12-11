"""Rádios (item 8, R1): o ``pool.radio`` reúne a store de rádios, o premium, os controles do dono e o estado em memória."""

from __future__ import annotations

import asyncio
import logging
from functools import cache
from typing import TYPE_CHECKING, Any

from cachetools import TTLCache

from empiremuse.rules.apoiador import support_link
from empiremuse.utils.radio.control import RadioControl
from empiremuse.utils.radio.custom_source import STOCK_SLOTS, ResolvedTracks
from empiremuse.utils.radio.directory import Directory
from empiremuse.utils.radio.custom_favorites import CustomFavorites
from empiremuse.utils.radio.favorites import RadioFavorites
from empiremuse.utils.radio.user_favorites import UserRadioFavorites
from empiremuse.utils.radio.lastfm_feed import LastFmFeed
from empiremuse.utils.radio.health import HealthChecker, StationHealth
from empiremuse.utils.radio.jukebox_radio import JukeboxRadio
from empiremuse.utils.radio.locations import LocationDataError, LocationTree
from empiremuse.utils.radio.manager import RadioManager
from empiremuse.utils.radio.premium import PremiumStore
from empiremuse.utils.radio.relay import RadioRelay
from empiremuse.utils.radio.service import RadioService
from empiremuse.utils.radio.setup import RadioSetup
from empiremuse.utils.radio.stations import StationStore
from empiremuse.utils.radio.store import RadioStore

if TYPE_CHECKING:
    from empiremuse.utils.client import BotPool


NOTICE_SECONDS = 60
INDEX_RETRY_DELAYS_S = (30, 120)  # os índices do rádio: 3 tentativas no total, depois desiste até a próxima subida

logger = logging.getLogger(__name__)


@cache
def load_locations() -> LocationTree | None:
    """A árvore de local fixa (R4), lida uma vez por processo; arquivo ausente ou inválido desliga o filtro e a busca por nome segue."""
    try:
        return LocationTree.load()
    except LocationDataError as error:
        logger.warning("Filtro de local das rádios desligado (%s)", error.reason)
        return None


def _relay_port(pool: Any) -> int:
    """``RADIO_RELAY_PORT`` já validada pelo ``config_loader`` (0 = efêmera); sem configuração (testes), efêmera."""
    config = getattr(pool, "config", None)
    port = config.get("RADIO_RELAY_PORT") if isinstance(config, dict) else None
    return port if isinstance(port, int) and not isinstance(port, bool) else 0


class RadioHub:
    """``pool.radio.store`` (rádios), ``.stations`` (estações do servidor), ``.premium`` (concessões e contador) e ``.service`` (o que roda agora)."""

    def __init__(self, pool: BotPool) -> None:
        self._pool = pool
        self.premium = PremiumStore(pool)
        self.control = RadioControl(pool)  # "pausar todas" (dono)
        self.store = RadioStore(pool, self.premium)
        self.stations = StationStore(pool, self.store)  # estações do servidor para a rádio personalizada (R5)
        self.stations.on_updated = self.reload_station
        self.resolved = ResolvedTracks(
            database_of=lambda: pool.database
        )  # faixas resolvidas e sem stream, em memória e em ``global.radio_resolved`` (R5)
        self.stock_slots = asyncio.Semaphore(
            STOCK_SLOTS
        )  # adiantados (a próxima faixa) ao mesmo tempo em todas as rádios do processo
        self.lastfm = LastFmFeed(pool)  # listas de gênero e de artistas do Last.fm (R5)
        self.favorites = RadioFavorites(pool)  # estações favoritas do servidor (painel da rádio ao vivo)
        self.custom_favorites = CustomFavorites(pool)  # favoritas da personalizada, POR MEMBRO
        self.service = RadioService(pool)
        self.manager = RadioManager(self, self.service)  # quem faz as rádios rodarem neste processo
        self.setup = RadioSetup(self, pool)  # configurar e redefinir: o Discord e o painel web chamam esta mesma porta
        self.locations = load_locations()  # Região → país → estado → cidade (R4); ``None`` = filtro desligado
        self.directory = Directory(
            state_index=self.locations.state_index if self.locations else None
        )  # Radio Browser (R3): busca, uuid -> estação, local, limites e cache
        self.user_favorites = UserRadioFavorites(pool, self)
        self.relay = RadioRelay(
            port=_relay_port(pool)
        )  # o único endereço que o Lavalink recebe: http://127.0.0.1:<porta>/r/<token>
        self.health = StationHealth(pool)  # estações indisponíveis (R-10)
        self.jukebox = JukeboxRadio(
            pool, self
        )  # o modo rádio da Jukebox (T-434 J2a): ao vivo tocado por um bot de música
        self.health_checker = HealthChecker(
            self,
            self._probe_station,
            referenced=self.manager.referenced_stations,
            recovered=self.manager.station_recovered,
        )
        self._notices: TTLCache = TTLCache(maxsize=512, ttl=NOTICE_SECONDS)

    def support_url(self) -> str:
        """O servidor de suporte configurado (``SUPPORT_SERVER``), lido a cada uso; vazio se não há ou não é um ``https://`` limpo."""
        config = getattr(self._pool, "config", None)
        return support_link(config.get("SUPPORT_SERVER") if isinstance(config, dict) else None)

    def forget_all(self) -> None:
        """Esquece o que as rádios guardam do banco em memória (depois do ``hardreset``). O premium fica: o documento também."""
        self.resolved._memory.clear()
        self.health._until.clear()
        self._notices.clear()
        self.control.forget()

    async def ensure_indexes(self, *, sleep: Any = asyncio.sleep) -> None:
        """Os índices do rádio no MongoDB, numa tarefa de fundo do boot (nunca segura a retomada): o de nome das estações e o TTL do cache de
        faixas. Falha passageira tenta de novo depois de ``INDEX_RETRY_DELAYS_S``; cada parte pronta não é refeita. O log leva só tipo e contagem."""
        pending = [self.stations.ensure_indexes, self.resolved.ensure_indexes]
        for delay in (*INDEX_RETRY_DELAYS_S, None):
            pending = [step for step in pending if not await step()]
            if not pending or delay is None:
                break
            await sleep(delay)
        if pending:
            logger.warning(
                "Índices do rádio: %d parte(s) não criada(s) depois de %d tentativas",
                len(pending),
                len(INDEX_RETRY_DELAYS_S) + 1,
            )

    async def reload_station(self, station: Any) -> None:
        """Uma estação do servidor foi editada: cada rádio LIGADA que a toca recarrega o pool (a troca passa pelo recuo, sem prender quem editou)."""
        for radio in await self.stations.radios_using(station.guild_id, station.id):
            await self.manager.change_station(radio)

    async def _probe_station(self, station: Any) -> bool:
        return await self.relay.probe(station.url_resolved, station.codec)

    def claim_notice(self, key: object) -> bool:
        """Um aviso por ``key`` (canal) a cada ``NOTICE_SECONDS``: ``True`` só para quem chegou primeiro na janela."""
        if key in self._notices:
            return False
        self._notices[key] = True
        return True
