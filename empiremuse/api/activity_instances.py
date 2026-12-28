"""As instâncias da Activity no Discord (contrato do player, núcleos 7 e 8b): quem está em cada uma, e a reconferência das sessões abertas.

Uma consulta por instância de cada vez, 4 no total, e a resposta serve por 30 s. Quem espera desiste em 5 s sem cancelar a chamada: a disnake
cancelada durante um limite global não solta mais as outras. O ``instance_id`` nunca vai ao log.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from itertools import batched
from typing import Any, Optional

import disnake
from disnake.http import Route

from empiremuse.panel.sessions import ActivityPlace, ActivitySessionStore, Session

logger = logging.getLogger(__name__)

LOOKUP_WAIT_S = 5.0
MAX_LOOKUPS = 4
KNOWN_S = 30.0  # a resposta do Discord serve por este tempo
FRESH_S = 5.0  # quem falta numa resposta mais velha que isto pode ter acabado de entrar
RECHECK_AFTER_S = 5 * 60.0
RECHECK_ON_SUBSCRIBE_S = 30.0
ROUND_S = 30.0
RECHECKS_AT_ONCE = 2  # sobram vagas de consulta para quem está abrindo a Activity
GUILD_CHANNEL = "gc"
INSTANCE_ROUTE = "/applications/{application_id}/activity-instances/{instance_id}"


class InstanceUnavailable(Exception):
    """O Discord não respondeu a tempo ou falhou: não diz se a instância existe."""


@dataclass(frozen=True)
class Instance:
    users: frozenset[str]
    guild_id: Optional[int]  # ``None`` fora de um canal de servidor


@dataclass(frozen=True)
class _Answer:
    """O que uma consulta trouxe. ``instance`` vazia sem ``failed``: a instância não existe ou não é nossa."""

    instance: Optional[Instance]
    failed: bool
    at: float


def _is_id(value: Any) -> bool:
    return isinstance(value, str) and value.isascii() and value.isdigit()


def parse_instance(data: Any, application_id: str, instance_id: str) -> Optional[Instance]:
    """A instância que o Discord devolveu, ou ``None`` se é de outro aplicativo ou outra instância. ``ValueError``: resposta ilegível."""
    if not isinstance(data, dict) or not isinstance(data.get("users"), list):
        raise ValueError("resposta inesperada")
    if data.get("application_id") != application_id or data.get("instance_id") != instance_id:
        return None
    location = data.get("location")
    place = location if isinstance(location, dict) else {}
    guild_id = place.get("guild_id")
    in_guild = place.get("kind") == GUILD_CHANNEL and _is_id(guild_id)
    return Instance(frozenset(filter(_is_id, data["users"])), int(guild_id) if in_guild else None)


class ActivityInstances:
    def __init__(
        self,
        pool: Any,
        store: ActivitySessionStore,
        clock: Callable[[], float],
        *,
        on_end: Callable[[], None] = lambda: None,
        wait_s: float = LOOKUP_WAIT_S,
    ) -> None:
        """``on_end``: chamado quando uma reconferência encerra uma sessão."""
        self._pool, self._store, self._clock = pool, store, clock
        self._on_end, self._wait_s = on_end, wait_s
        self._known: dict[str, _Answer] = {}
        self._flights: dict[str, asyncio.Task[_Answer]] = {}
        self._slots = asyncio.Semaphore(MAX_LOOKUPS)
        self._rechecks: dict[str, asyncio.Task[None]] = {}  # pelas aberturas do estado ao vivo, por sessão
        self._refused: Counter[str] = Counter()
        self._task: Optional[asyncio.Task[None]] = None
        self._warned_app = False

    # ------------------------------------------------------------------ ligada ou não

    def main_app_id(self) -> Optional[str]:
        """O aplicativo do bot principal; ``None`` enquanto ele não está pronto."""
        app_id = getattr(getattr(self._pool, "main_bot", None), "application_id", None)
        return str(app_id) if app_id else None

    def is_ours(self, login_app_id: str) -> Optional[bool]:
        """O aplicativo do login é o do bot principal? Senão a Activity fica desligada. ``None``: ainda não dá para saber."""
        main = self.main_app_id()
        if main is None or not login_app_id:
            return None
        if main != login_app_id and not self._warned_app:
            self._warned_app = True
            logger.error("Activity desligada: PANEL_OAUTH_CLIENT_ID não é o aplicativo do bot principal.")
        return main == login_app_id

    # ------------------------------------------------------------------ consulta

    def is_known(self, instance_id: str) -> bool:
        return self._fresh_answer(instance_id) is not None

    def _fresh_answer(self, instance_id: str) -> Optional[_Answer]:
        answer = self._known.get(instance_id)
        return answer if answer is not None and self._clock() - answer.at <= KNOWN_S else None

    async def exists(self, instance_id: str) -> bool:
        return (await self._read(instance_id)).instance is not None

    async def find(self, instance_id: str, user_id: str) -> Optional[Instance]:
        """A instância, se a pessoa está nela. Quem falta numa resposta velha ganha uma consulta nova. ``InstanceUnavailable`` sem resposta."""
        answer = await self._read(instance_id)
        if answer.instance is not None and user_id not in answer.instance.users:
            if self._clock() - answer.at <= FRESH_S:
                return None
            answer = await self._ask(instance_id)
        instance = answer.instance
        return instance if instance is not None and user_id in instance.users else None

    async def _read(self, instance_id: str) -> _Answer:
        return self._fresh_answer(instance_id) or await self._ask(instance_id)

    async def _ask(self, instance_id: str) -> _Answer:
        asked_at = self._clock()
        try:
            async with asyncio.timeout(self._wait_s):
                answer = await self._flight(instance_id, asked_at)
        except TimeoutError:
            raise InstanceUnavailable from None
        if answer.failed:
            raise InstanceUnavailable
        return answer

    async def _flight(self, instance_id: str, asked_at: float) -> _Answer:
        if instance_id not in self._flights:
            await self._slots.acquire()  # quem desiste aqui não deixa consulta para depois
            answer = self._known.get(instance_id)
            if instance_id in self._flights:
                self._slots.release()
            elif answer is not None and answer.at >= asked_at:  # outra consulta a trouxe durante a espera
                self._slots.release()
                return answer
            else:
                flight = asyncio.get_running_loop().create_task(self._fetch(instance_id))
                self._flights[instance_id] = flight
                flight.add_done_callback(lambda _: self._landed(instance_id))
        return await asyncio.shield(self._flights[instance_id])

    def _landed(self, instance_id: str) -> None:
        self._flights.pop(instance_id, None)
        self._slots.release()

    async def _fetch(self, instance_id: str) -> _Answer:
        """Nunca levanta: quem esperava pode já ter desistido."""
        try:
            instance = await self._request(instance_id)
        except Exception as error:  # noqa: BLE001 - só o tipo vai ao log: o texto pode ter o endereço
            logger.warning("Activity: consulta da instância falhou (%s)", type(error).__name__)
            return _Answer(None, True, self._clock())
        answer = _Answer(instance, False, self._clock())
        self._prune()
        if instance is None:
            self._known.pop(instance_id, None)
        else:
            self._known[instance_id] = answer
        return answer

    async def _request(self, instance_id: str) -> Optional[Instance]:
        app_id = self.main_app_id()
        if app_id is None:
            raise InstanceUnavailable
        # o id vai como parâmetro: a disnake põe o modelo do caminho no aviso de limite
        route = Route("GET", INSTANCE_ROUTE, application_id=app_id, instance_id=instance_id)
        try:
            data = await self._pool.main_bot.http.request(route)
        except disnake.NotFound:
            return None
        return parse_instance(data, app_id, instance_id)

    def _prune(self) -> None:
        now = self._clock()
        self._known = {key: answer for key, answer in self._known.items() if now - answer.at <= KNOWN_S}

    # ------------------------------------------------------------------ quem está com ela aberta

    def _of(self, guild_id: int, user_id: int) -> list[ActivityPlace]:
        return [
            session.place
            for _, session in self._store.sessions()
            if session.place is not None and session.place.guild_id == guild_id and session.user.id == str(user_id)
        ]

    def has_session(self, guild_id: int, user_id: int) -> bool:
        return bool(self._of(guild_id, user_id))

    async def is_open(self, guild_id: int, user_id: int) -> bool:
        """A pessoa ainda está na Activity deste servidor? A sessão dura minutos depois de a tela fechar, então quem diz é o Discord; sem
        resposta dele vale a sessão."""
        for place in self._of(guild_id, user_id):
            try:
                instance = await self.find(place.instance_id, str(user_id))
            except InstanceUnavailable:
                return True
            if instance is not None and instance.guild_id == guild_id:
                return True
        return False

    # ------------------------------------------------------------------ reconferência das sessões

    def recheck_soon(self, id_hash: str, session: Session) -> None:
        """Reconfere sem segurar quem chamou, se a última vez foi há mais de 30 s."""
        if id_hash in self._rechecks or self._store.unconfirmed_for(session) <= RECHECK_ON_SUBSCRIBE_S:
            return
        task = asyncio.get_running_loop().create_task(self._recheck([(id_hash, session)]))
        self._rechecks[id_hash] = task
        task.add_done_callback(lambda _: self._rechecks.pop(id_hash, None))

    async def recheck_due(self) -> None:
        """Uma rodada: as sessões sem conferência há 5 min. Sem resposta, a sessão fica até o prazo da loja (10 min)."""
        due: dict[str, list[tuple[str, Session]]] = {}
        for id_hash, session in self._store.sessions():
            if session.place is not None and self._store.unconfirmed_for(session) >= RECHECK_AFTER_S:
                due.setdefault(session.place.instance_id, []).append((id_hash, session))
        for group in batched(due.values(), RECHECKS_AT_ONCE):
            await asyncio.gather(*map(self._recheck, group))

    async def _recheck(self, sessions: list[tuple[str, Session]]) -> None:
        """``sessions``: todas da mesma instância."""
        for id_hash, session in sessions:
            if not self._store.active(id_hash, session):
                continue
            place = session.place
            assert place is not None
            try:
                instance = await self.find(place.instance_id, session.user.id)
            except InstanceUnavailable:
                return
            if instance is not None and instance.guild_id == place.guild_id:
                self._store.confirm(id_hash, session)
            else:
                self._store.discard(id_hash)
                self._store.left_instance(session.user.id, place.instance_id)
                self._on_end()

    # ------------------------------------------------------------------ tarefa de fundo

    def note_refusal(self, reason: str) -> None:
        """Conta uma abertura recusada; a rodada põe os totais no log, por motivo e sem nenhum id."""
        self._refused[reason] += 1

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self._task = loop.create_task(self._run())

    def stop(self) -> None:
        """Encerramento do bot. As consultas em voo terminam sozinhas."""
        for task in (self._task, *self._rechecks.values()):
            if task is not None:
                task.cancel()
        self._task = None

    def forget_all(self) -> None:
        self._known.clear()

    async def round(self) -> None:
        self._prune()
        if self._refused:
            refused, self._refused = self._refused, Counter()
            totals = ", ".join(f"{reason}={count}" for reason, count in sorted(refused.items()))
            logger.info("Activity: aberturas recusadas: %s", totals)
        await self.recheck_due()

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(ROUND_S)
            try:
                await self.round()
            except Exception as error:  # noqa: BLE001 - a próxima rodada segue; só o tipo vai ao log
                logger.warning("Activity: a rodada falhou (%s)", type(error).__name__)
