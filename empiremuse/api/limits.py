"""Limites da API (contrato T-456 §7 m7): memória, processo único, janela de 1 minuto."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Callable

from empiremuse.api.errors import rate_limited
from empiremuse.panel.ratelimit import RateLimiter

USER_READ_PER_MINUTE = 120
USER_WRITE_PER_MINUTE = 20
KEY_PER_MINUTE = 600
PLAYER_READ_PER_MINUTE = 30
PLAYER_ACTIONS_BURST, PLAYER_ACTIONS_WINDOW_S = (
    20,
    10,
)  # 120 por minuto, no máximo 20 seguidas (o volume arrastado conta)
PLAYER_QUEUE_PER_MINUTE = 20
PLAYER_RADIO_PER_MINUTE = 10
PLAYER_RADIOS_PER_MINUTE = 30  # a prateleira de rádios da tela Início
PLAYER_SERVER_PLAYLISTS_PER_MINUTE = 30  # só a lista: abrir uma gasta o de ``resolve``
PLAYER_ENGINES_PER_MINUTE = 30
PLAYER_SEARCH_PER_MINUTE = 15
PLAYER_RESOLVE_PER_MINUTE = 15
PLAYER_COVERS_PER_MINUTE = 240
PLAYLISTS_READ_PER_MINUTE = 60
PLAYLISTS_WRITE_PER_MINUTE = 30
PLAYLISTS_EXPORT_PER_MINUTE = 5
CONNECTIONS_PER_MINUTE = 6  # de cada um dos quatro baldes das contas ligadas
DISCOVER_PER_MINUTE = 30  # as listas da home juntas
FAVORITES_CHECK_PER_MINUTE = 60
SESSIONS_PER_MINUTE = 120
ACTIVITY_SIGNED_PER_MINUTE = 300  # aberturas com a pessoa assinada pelo proxy do Discord, todas juntas
ACTIVITY_INSTANCE_PER_MINUTE = 10  # sem a assinatura: por instância
ACTIVITY_LOOKUPS_PER_MINUTE = 30  # sem a assinatura: as instâncias que o bot não conhece, todas juntas
ACTIVITY_EXCHANGES, ACTIVITY_EXCHANGES_WAITING = 4, 20
ACTIVITY_BUSY_RETRY_S = 5
KEY_FAILURES_PER_MINUTE = 30
WARN_WINDOW_SECONDS = 60
MAX_WARNED_PEERS = 1000


class ActivityExchanges:
    """As trocas de ``code``: 4 por vez e 20 na espera; daí em diante ``429``."""

    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(ACTIVITY_EXCHANGES)
        self._inside = 0

    @asynccontextmanager
    async def turn(self) -> AsyncIterator[None]:
        if self._inside >= ACTIVITY_EXCHANGES + ACTIVITY_EXCHANGES_WAITING:
            raise rate_limited(ACTIVITY_BUSY_RETRY_S)
        self._inside += 1
        try:
            async with self._slots:
                yield
        finally:
            self._inside -= 1


class ApiLimits:
    """Os baldes: leitura e escrita por ``user_id`` (conferidos antes do da chave), a chave de serviço, a criação de
    sessões e as falhas de chave por par TCP (só elas contam; ``401`` de sessão nunca entra aqui)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.user_read = RateLimiter(USER_READ_PER_MINUTE, clock=clock)
        self.user_write = RateLimiter(USER_WRITE_PER_MINUTE, clock=clock)
        self.key = RateLimiter(KEY_PER_MINUTE, clock=clock)
        # as rotas do player têm baldes próprios por pessoa: uma call movimentada não gasta os do resto do painel nem o da chave
        self.player_read = RateLimiter(PLAYER_READ_PER_MINUTE, clock=clock)
        self.player_actions = RateLimiter(PLAYER_ACTIONS_BURST, PLAYER_ACTIONS_WINDOW_S, clock=clock)
        self.player_queue = RateLimiter(PLAYER_QUEUE_PER_MINUTE, clock=clock)
        # tocar rádio não passa pelo ``control_lock`` nem pela vaga de uma ação por pessoa: além do balde das ações, tem o próprio
        self.player_radio = RateLimiter(PLAYER_RADIO_PER_MINUTE, clock=clock)
        self.player_radios = RateLimiter(PLAYER_RADIOS_PER_MINUTE, clock=clock)
        self.player_server_playlists = RateLimiter(PLAYER_SERVER_PLAYLISTS_PER_MINUTE, clock=clock)
        self.player_engines = RateLimiter(PLAYER_ENGINES_PER_MINUTE, clock=clock)
        self.player_search = RateLimiter(PLAYER_SEARCH_PER_MINUTE, clock=clock)
        self.player_resolve = RateLimiter(PLAYER_RESOLVE_PER_MINUTE, clock=clock)
        self.player_covers = RateLimiter(PLAYER_COVERS_PER_MINUTE, clock=clock)
        self.playlists_read = RateLimiter(PLAYLISTS_READ_PER_MINUTE, clock=clock)
        self.playlists_write = RateLimiter(PLAYLISTS_WRITE_PER_MINUTE, clock=clock)
        self.playlists_export = RateLimiter(PLAYLISTS_EXPORT_PER_MINUTE, clock=clock)
        # num balde só, abrir a tela, ligar as contas e ver as duas listas já passaria do limite
        self.connections_read = RateLimiter(CONNECTIONS_PER_MINUTE, clock=clock)
        self.connections_write = RateLimiter(CONNECTIONS_PER_MINUTE, clock=clock)
        self.connections_playlists = RateLimiter(CONNECTIONS_PER_MINUTE, clock=clock)
        self.connections_export = RateLimiter(CONNECTIONS_PER_MINUTE, clock=clock)
        self.discover = RateLimiter(DISCOVER_PER_MINUTE, clock=clock)
        # a tela confere as estrelas a cada mudança da fila: quem mexe nela não gasta as leituras dos outros
        self.favorites_check = RateLimiter(FAVORITES_CHECK_PER_MINUTE, clock=clock)
        self.sessions = RateLimiter(SESSIONS_PER_MINUTE, clock=clock)
        # abrir a Activity nunca gasta o balde da chave, de que o painel vive
        self.activity_signed = RateLimiter(ACTIVITY_SIGNED_PER_MINUTE, clock=clock)
        self.activity_instance = RateLimiter(ACTIVITY_INSTANCE_PER_MINUTE, clock=clock)
        self.activity_lookups = RateLimiter(ACTIVITY_LOOKUPS_PER_MINUTE, clock=clock)
        self.activity_exchanges = ActivityExchanges()
        self.key_failures = RateLimiter(KEY_FAILURES_PER_MINUTE, clock=clock)
        self._clock = clock
        self._warned_until: dict[str, float] = {}

    def should_warn(self, peer: str) -> bool:
        """Um aviso por par e por janela (nunca um por requisição bloqueada)."""
        now = self._clock()
        if len(self._warned_until) >= MAX_WARNED_PEERS:
            self._warned_until = {p: t for p, t in self._warned_until.items() if t > now}
        if self._warned_until.get(peer, 0.0) > now:
            return False
        self._warned_until[peer] = now + WARN_WINDOW_SECONDS
        return True
