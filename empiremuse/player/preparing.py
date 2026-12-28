"""Quem conta com um player parado. Um pedido recusado só desfaz o player que ele mesmo criou, se ninguém mais conta com ele."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Hashable
from typing import Any
from weakref import WeakKeyDictionary

PREPARING_S = 15 * 60  # a vida de uma interação: a marca de um comando que nunca disse que terminou deixa de contar

# o painel desiste de um pedido que passa 5 s sem resposta: os dois prazos, juntos, cabem nele
CLOSING_WAIT_S = 3  # quanto a vaga de criação espera o player desfeito sair do servidor
ANSWER_WAIT_S = 1  # quanto a resposta da recusa espera a remoção, que segue sozinha

logger = logging.getLogger(__name__)


def request_of(inter: Any) -> Hashable:
    """O que identifica o pedido de um comando ou botão até o fim dele (o contexto de prefixo só tem a mensagem)."""
    return getattr(inter, "id", None) or getattr(getattr(inter, "message", None), "id", None) or id(inter)


def is_idle(player: Any) -> bool:
    """Um player que ninguém ouve nem espera: sem música, fila, pedido, rádio ou estação, e que não fica na call à espera de música."""
    return (
        player.current is None
        and not player.queue
        and not player.requests.items
        and not (player.is_closing or player.locked or player.keep_connected)
        and player.radio_mode is None
        and player.station is None
        and getattr(player, "radio_id", None) is None  # só o player da rádio 24 h tem o atributo
    )


class Preparing:
    """``creating``: a vaga de criar o player de um servidor."""

    def __init__(self, now: Callable[[], float], creating: Callable[[int], asyncio.Lock]) -> None:
        self.now, self.creating = now, creating
        self._requests: WeakKeyDictionary[Any, dict[Hashable, float]] = WeakKeyDictionary()
        self._made: WeakKeyDictionary[Any, Hashable] = WeakKeyDictionary()
        self._removals: set[asyncio.Task[None]] = set()
        self._closed = False

    async def aclose(self) -> None:
        """No encerramento: cancela e espera as remoções em curso, e nenhuma outra começa (os bots fecham os players)."""
        self._closed = True
        removals = list(self._removals)
        for removal in removals:
            removal.cancel()
        await asyncio.gather(*removals, return_exceptions=True)

    def _others(self, player: Any, request: Hashable) -> dict[Hashable, float]:
        now = self.now()
        marks = self._requests.get(player, {})
        return {who: at for who, at in marks.items() if who != request and now - at < PREPARING_S}

    def mark(self, player: Any, request: Hashable, *, made: bool = False) -> None:
        """``request`` conta com este player até o ``finish``. ``made``: ele acabou de criá-lo; se a retomada da sessão o criou
        durante as leituras, o player é dela."""
        self._requests[player] = self._others(player, request) | {request: self.now()}
        if made and not player._session_resuming:
            self._made[player] = request

    async def finish(self, request: Hashable, *, refused: bool) -> None:
        """O pedido terminou, também o cancelado. Recusado: desfaz o player que ele criou, numa tarefa própria, que nem o cancelamento nem
        a demora do pedido interrompem."""
        for player in [player for player, marks in self._requests.items() if request in marks]:
            self._requests[player] = self._others(player, request)
        for player in [player for player, maker in self._made.items() if maker == request]:
            del self._made[player]
            if refused and not self._closed:
                removal = asyncio.create_task(self._remove(player, request))
                self._removals.add(removal)
                removal.add_done_callback(self._removals.discard)
                await asyncio.wait({removal}, timeout=ANSWER_WAIT_S)

    async def _remove(self, player: Any, request: Hashable) -> None:
        """Desfaz o player na vaga de criação, se está parado e ninguém mais conta com ele; se alguém conta, a criação passa para
        ele. A vaga só passa depois que o player saiu do servidor: quem a esperava não o recebe."""
        try:
            async with self.creating(player.guild_id):
                if others := self._others(player, request):
                    self._made[player] = next(reversed(others))  # a marca viva mais nova; o último recusado o desfaz
                elif is_idle(player):
                    await player.destroy()
                    await asyncio.wait({player.closing}, timeout=CLOSING_WAIT_S)
        except Exception as error:  # noqa: BLE001 - a recusa já foi decidida; só o tipo vai ao log
            logger.error("O player de um pedido recusado não foi desfeito (%s)", type(error).__name__)
