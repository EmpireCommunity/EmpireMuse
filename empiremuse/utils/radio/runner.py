"""O ciclo de vida de UMA rádio (item 8, R1): reconexão com recuo, pausa e retomada por presença, pausa geral do dono e os limites do processo.

É um núcleo sem Discord nem Lavalink: tudo que toca o mundo entra pelas ``RadioPorts`` (conectar, tocar a faixa virtual na posição, parar o
fluxo, contar ouvintes, conferir premium e canal, relógio e sono). Assim as garantias de segurança são testáveis com relógio falso:

- **R-1:** cada retomada e cada reconexão confere de novo o premium (cache de 30 s do ``PremiumStore``); sem premium, canal apagado ou sem
  permissão de conectar a rádio vira DESLIGADA (a transição do contador é da store) e o log leva só um WARNING sem IDs.
- **R-3:** retomadas em fila global (2 por vez, 1 s entre elas), reconexão de voz com semáforo global de 2 e retomada por presença com
  semáforo global de 3; o recuo tem jitter de ±20 %.
- **R-5:** pausa só depois de 30 s sem ouvinte (não ensurdecido) e retomada 5 s depois de um ouvinte chegar; toda queda, mudança de canal ou
  desconexão, inclusive a feita por membro, passa pelo recuo (5, 10, 20, 40, 60 s e depois 60 s). Nunca há volta imediata.
- **Parada de verdade:** ``stop()`` e ``_shutdown`` marcam o runner como parado e todo ``await`` do ciclo confere isso antes de seguir, então uma
  volta já agendada (recuo, fila de retomada) nunca religa uma rádio desligada. A reconferência do direito também é periódica (30 s), então
  uma revogação para quem está tocando para ouvintes e nunca pausa.
- **Pausa geral do dono:** a rádio para o fluxo, fica na call e nada a retoma (presença, botão, ``ligar``, subida) até o dono retomar.

O relógio virtual da rádio personalizada nunca para: a posição ao voltar a tocar é calculada pelo tempo decorrido desde que ela ligou.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol, TypeVar

from empiremuse.rules.radio import SKIP_COOLDOWN_S, backoff_s, should_pause, should_resume, virtual_position
from empiremuse.utils.radio.service import RadioState

logger = logging.getLogger(__name__)

T = TypeVar("T")

RESUME_CONCURRENCY = 2
RESUME_SPACING_S = 1.0
RECONNECT_CONCURRENCY = 2
PRESENCE_CONCURRENCY = 3
SWEEP_CONCURRENCY = 2
STABLE_AFTER_S = 120.0  # conectada por tanto tempo, a próxima queda recomeça o recuo do início
OUT_OF_CALL_TICKS = (
    2  # passos seguidos fora da call até o vigia religar (a rádio volta pelo recuo, sem depender do evento do Discord)
)
TURN_OFF_DEADLINE_S = (
    8.0  # registrar a perda do direito (banco e saída da call): abaixo dos 10 s que o pool espera as rádios ao fechar
)
VERDICT_EVERY_S = 30.0  # reconfere premium/canal/permissão de quem está tocando ou pausada


class Phase(StrEnum):
    OFF = "off"
    CONNECTING = "connecting"
    PLAYING = "playing"
    PAUSED_PRESENCE = "paused_presence"  # sem ouvinte: o fluxo está parado, o bot segue na call
    PAUSED_OWNER = "paused_owner"  # pausa geral do dono
    PAUSED_ADMIN = "paused_admin"  # botão "pausar" do painel da call: nada retoma sozinho
    RECONNECTING = "reconnecting"
    STANDBY = (
        "standby"  # na call, com o painel, esperando alguém escolher a estação (o ``/radio setup`` não pede estação)
    )


class Allowed(StrEnum):
    YES = "yes"
    NO_PREMIUM = "no_premium"
    NO_CHANNEL = "no_channel"
    NO_PERMISSION = "no_permission"
    DISABLED = "disabled"  # a rádio foi desligada por fora (comando, painel, revogação) e o runner ainda não soube


class RadioPorts(Protocol):
    """Tudo que o runner pede ao mundo. O adaptador real (Discord + Lavalink) e o dublê dos testes implementam isto."""

    def now(self) -> float: ...
    def wall(self) -> float: ...
    def clock_origin(self) -> float | None: ...
    def jitter(self) -> float: ...
    async def sleep(self, seconds: float) -> None: ...
    async def allowed(self) -> Allowed: ...
    async def connect(self) -> bool: ...
    async def prepare(self) -> None: ...
    async def play_virtual(self, index: int, position_ms: int) -> None: ...
    async def skip_track(self) -> None: ...
    async def ensure_panel(self) -> None: ...
    async def stop_stream(self) -> None: ...
    def radio_stopped(self) -> None: ...
    def listeners(self) -> int: ...
    def paused_all(self) -> bool: ...
    async def turn_off(self, reason: Allowed) -> None: ...
    def durations_ms(self) -> list[int]: ...
    def in_channel(self) -> bool: ...
    def has_source(self) -> bool: ...


@dataclass
class ProcessLimits:
    """Os limites globais do processo, compartilhados por todas as rádios."""

    resume: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(RESUME_CONCURRENCY))
    reconnect: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(RECONNECT_CONCURRENCY))
    presence: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(PRESENCE_CONCURRENCY))
    sweep: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(SWEEP_CONCURRENCY))
    spacing_s: float = RESUME_SPACING_S

    async def resumed(self, ports: RadioPorts, action: Callable[[], Awaitable[T]]) -> T:
        """UMA tentativa pela fila global: 2 por vez, com ``spacing_s`` entre o fim de uma e a vaga seguinte. Quem falha repete FORA da vaga."""
        async with self.resume:
            result = await action()
            await ports.sleep(self.spacing_s)
            return result


class RadioRunner:
    def __init__(
        self,
        radio_id: str,
        ports: RadioPorts,
        limits: ProcessLimits,
        *,
        publish: Callable[[RadioState | None], None],
    ) -> None:
        self.radio_id = radio_id
        self.ports = ports
        self.limits = limits
        self._publish = publish
        self.phase = Phase.OFF
        self.attempt = 0
        self.connected_at: float | None = None
        self.empty_since: float | None = None
        self.listening_since: float | None = None
        self.virtual_origin: float | None = (
            None  # época (relógio de parede) em que a programação virtual começou; vem do banco no reinício
        )
        self._stopped = False
        self.admin_paused = False
        self._last_skip: float | None = None
        self._tick_lock = asyncio.Lock()
        self._out_ticks = 0
        self._retry_deadline: float | None = (
            None  # quando o recuo atual acaba (relógio do ``ports.now``): o painel mostra "tentando de novo em N s"
        )
        self.on_air_since: float | None = None  # relógio de parede de quando a rádio começou a tocar ("no ar há N min")
        self._last_verdict: float | None = None

    @property
    def stopped(self) -> bool:
        return self._stopped

    # ------------------------------------------------------------------ estado

    def retry_seconds(self) -> int | None:
        """Quanto falta para a próxima tentativa (só com a rádio fora do ar, esperando o recuo); senão ``None``."""
        if self.phase not in (Phase.RECONNECTING, Phase.CONNECTING) or self._retry_deadline is None:
            return None
        return max(0, math.ceil(self._retry_deadline - self.ports.now()))

    def _set(self, phase: Phase) -> None:
        if phase is Phase.PLAYING and self.phase is not Phase.PLAYING:
            self.on_air_since = self.ports.wall()
        elif phase in (Phase.OFF, Phase.RECONNECTING, Phase.CONNECTING, Phase.STANDBY):
            self.on_air_since = None
        self.phase = phase
        if phase is Phase.OFF:
            self._publish(None)
            return
        self._publish(self._state(phase))

    def _state(self, phase: Phase) -> RadioState:
        return RadioState(
            playing=phase is Phase.PLAYING,
            paused_by_owner=phase is Phase.PAUSED_OWNER,
            paused_by_admin=phase is Phase.PAUSED_ADMIN,
            offline=phase in (Phase.CONNECTING, Phase.RECONNECTING),
        )

    async def _verdict(self) -> Allowed | None:
        """A conferência de premium/canal/permissão. Falha do banco ou do Discord NÃO desliga a rádio: devolve ``None`` ("não sei agora") e
        quem chama tenta de novo depois do recuo ou espera a próxima oportunidade."""
        self._last_verdict = self.ports.now()
        try:
            return await self.ports.allowed()
        except Exception as error:  # noqa: BLE001 - só o tipo vai ao log (R-12)
            logger.warning("Rádio sem conferir o direito agora (%s)", type(error).__name__)
            return None

    # ------------------------------------------------------------------ ligar / desligar

    async def start(self) -> None:
        """Liga a rádio: uma tentativa e, se não deu, o recuo (a fila global só segura a vaga da PRIMEIRA tentativa; ver ``try_start``)."""
        if await self.try_start():
            return
        await self.retry()

    async def try_start(self) -> bool:
        """A primeira tentativa de ligar. ``True`` = resolvida (tocando, pausada, parada ou desligada); ``False`` = precisa do recuo (``retry``)."""
        if self._stopped:
            return True
        verdict = await self._verdict()
        if self._stopped:
            return True
        if verdict is not None and verdict is not Allowed.YES:
            await self._shutdown(verdict)
            return True
        self._set(Phase.CONNECTING)
        if self.virtual_origin is None:
            self.virtual_origin = self.ports.clock_origin() or self.ports.wall()
        if verdict is None:
            return False
        return await self._attempt()

    async def stop(self) -> None:
        """Desligada por quem manda (comando, painel): para o fluxo e esquece o estado. O contador é da store. Nada mais religa este runner."""
        await self._halt()

    async def _shutdown(self, reason: Allowed) -> None:
        logger.warning("Rádio desligada (%s)", reason.value)  # sem IDs, sem nomes (R-12)
        cancelled = False
        try:
            await self._halt()
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            # Mesmo cancelada no meio (fechamento do bot, desligamento concorrente) a perda do direito vai à store: ``set_enabled``
            # é idempotente, então quem já desligou não perde a autoria, e o ``deactivate`` não cancela a própria tarefa.
            if not cancelled:
                await self._turn_off(reason)  # sem cancelamento, a falha dele (inclusive o prazo) sobe como sempre
            else:
                try:
                    await self._turn_off(reason)
                except Exception as error:  # noqa: BLE001 - a CancelledError original segue; só o tipo vai ao log (R-12)
                    logger.warning("Perda do direito da rádio não registrada ao cancelar (%s)", type(error).__name__)

    async def _turn_off(self, reason: Allowed) -> None:
        """``turn_off`` com prazo: um banco ou Discord que não responde não segura o desligamento. Roda NESTA tarefa, porque o
        ``deactivate`` poupa a tarefa atual e cancelaria a partida se ela fosse outra."""
        async with asyncio.timeout(TURN_OFF_DEADLINE_S):
            await self.ports.turn_off(reason)

    async def _halt(self) -> None:
        """Para de vez e chega SEMPRE ao ``OFF``: uma falha ao fechar o fluxo ou ao cancelar o redesenho vai ao log e não deixa a
        rádio "ligada" nem pula o ``turn_off`` de quem perdeu o direito."""
        self._stopped = True
        try:
            await self.ports.stop_stream()
        except Exception as error:  # noqa: BLE001 - só o tipo vai ao log (R-12)
            logger.warning("Fluxo da rádio não fechou ao desligar (%s)", type(error).__name__)
        finally:
            try:
                self.ports.radio_stopped()  # o redesenho pendente não segue
            except Exception as error:  # noqa: BLE001 - só o tipo vai ao log (R-12)
                logger.warning("Redesenho da rádio não cancelado ao desligar (%s)", type(error).__name__)
            self._set(Phase.OFF)

    # ------------------------------------------------------------------ reconexão (R-5, R-3, R-1)

    async def _attempt(self) -> bool:
        """UMA conexão e o que vem depois. ``True`` = resolvida; ``False`` = volta pelo recuo."""
        async with self.limits.reconnect:
            connected = await self.ports.connect()
        if self._stopped:
            await self.ports.stop_stream()  # desligada enquanto conectava: sai sem tocar
            return True
        if not connected:
            self._set(Phase.RECONNECTING)
            return False
        self.connected_at = self.ports.now()
        try:
            await self.ports.ensure_panel()  # o painel da call volta com o bot; falha dele nunca derruba a rádio
        except Exception as error:  # noqa: BLE001 - só o tipo vai ao log (R-12)
            logger.warning("Painel da rádio não enviado (%s)", type(error).__name__)
        try:
            await self._after_connected()
        except Exception as error:  # noqa: BLE001 - playlist que não carrega, Lavalink fora: volta pelo recuo
            logger.warning("Rádio conectada mas sem tocar (%s)", type(error).__name__)
            self._set(Phase.RECONNECTING)
            return False
        return True

    async def retry(self) -> None:
        """O recuo (5, 10, 20, 40, 60 s...): espera, reconfere premium/canal/permissão e tenta de novo. Nunca há volta imediata."""
        while not self._stopped and self.phase is not Phase.OFF:
            delay = self._backoff()
            self._retry_deadline = self.ports.now() + delay
            await self.ports.sleep(delay)
            self._retry_deadline = None
            self.attempt += 1
            if self._stopped:
                return
            verdict = await self._verdict()
            if self._stopped:
                return
            if verdict is None:
                continue  # não deu para conferir: não conecta às cegas, espera o próximo recuo
            if verdict is not Allowed.YES:
                await self._shutdown(verdict)
                return
            if await self._attempt():
                return
            await self._after_failed_attempt()

    def _backoff(self) -> float:
        return backoff_s(self.attempt, self.ports.jitter())

    async def _after_failed_attempt(self) -> None:
        """Gancho: a rádio ao vivo conta o ciclo de tentativas e troca para a reserva."""

    def lost_channel(self) -> bool:
        """Pelo segundo passo seguido o bot não está na call enquanto a rádio devia estar nela (alguém o desconectou e nenhum evento chegou):
        quem chama (o gerente) religa pelo recuo. Dois passos seguidos, para não confundir com uma mudança de canal em curso."""
        connected = self.phase in (
            Phase.PLAYING,
            Phase.PAUSED_PRESENCE,
            Phase.PAUSED_OWNER,
            Phase.PAUSED_ADMIN,
            Phase.STANDBY,
        )
        in_channel = getattr(self.ports, "in_channel", None)  # portas sem a leitura (dublês) contam como "na call"
        if self._stopped or not connected or in_channel is None or in_channel():
            self._out_ticks = 0
            return False
        self._out_ticks += 1
        return self._out_ticks >= OUT_OF_CALL_TICKS

    def reconnect_now(self) -> bool:
        """Fora do ar e esperando o recuo: acorda a espera e tenta já (painel). ``False`` se não há espera a encurtar."""
        wake = getattr(self.ports, "wake_retry", None)
        if self.phase not in (Phase.RECONNECTING, Phase.CONNECTING) or self._retry_deadline is None or wake is None:
            return False
        wake()
        return True

    async def on_disconnect(self) -> None:
        """Queda, mudança de canal ou desconexão (inclusive por membro): sempre pelo recuo, nunca volta imediata."""
        if self._stopped or self.phase in (Phase.OFF, Phase.RECONNECTING, Phase.CONNECTING):
            return  # já voltando: os eventos seguintes se juntam à volta em curso
        now = self.ports.now()
        if self.connected_at is not None and now - self.connected_at >= STABLE_AFTER_S:
            self.attempt = 0
        self._set(Phase.RECONNECTING)
        await self.ports.stop_stream()
        await self.retry()

    # ------------------------------------------------------------------ depois de conectar

    def _has_source(self) -> bool:
        has_source = getattr(self.ports, "has_source", None)  # portas sem a leitura (dublês) contam como "tem estação"
        return True if has_source is None else bool(has_source())

    async def leave_standby(self) -> None:
        """Escolheram a estação enquanto a rádio esperava: toca já (o bot está na call), sem esperar o recuo."""
        if self._stopped or self.phase is not Phase.STANDBY:
            return
        self.attempt = 0
        self._set(Phase.CONNECTING)
        if not await self._attempt():
            await self.retry()

    async def _after_connected(self) -> None:
        if not self._has_source():
            self._set(Phase.STANDBY)
            return
        if self.ports.paused_all():
            self._set(Phase.PAUSED_OWNER)
            return
        if self.admin_paused:
            self._set(Phase.PAUSED_ADMIN)
            return
        if self.ports.listeners() == 0:
            self.empty_since = self.ports.now()
            self.listening_since = None
            self._set(Phase.PAUSED_PRESENCE)
            return
        await self._play()

    async def _load_source(self) -> None:
        await self.ports.prepare()  # carrega a playlist: a posição virtual depende da duração das faixas

    async def _start_source(self) -> None:
        origin = self.virtual_origin if self.virtual_origin is not None else self.ports.wall()
        elapsed_ms = max(0, int((self.ports.wall() - origin) * 1000))
        index, position = virtual_position(self.ports.durations_ms(), elapsed_ms)
        await self.ports.play_virtual(index, position)

    async def _play(self) -> None:
        await self._load_source()
        if self._stopped:
            return
        if self.ports.paused_all():  # o dono pausou enquanto a playlist carregava: nada toca
            self._set(Phase.PAUSED_OWNER)
            return
        if self.admin_paused:  # o administrador também
            self._set(Phase.PAUSED_ADMIN)
            return
        await self._start_source()
        if self._stopped:
            await self.ports.stop_stream()
            return
        # quem saiu (ou chegou) durante a carga conta de agora: não se apaga o relógio de ausência de quem já estava sozinho
        if self.ports.listeners() == 0:
            self.empty_since, self.listening_since = self.ports.now(), None
        else:
            self.empty_since = self.listening_since = None
        self._set(Phase.PLAYING)

    # ------------------------------------------------------------------ presença (R-5)

    async def on_presence(self, listeners: int) -> None:
        """Alguém entrou, saiu ou ensurdeceu: só registra desde quando a call está vazia/ocupada; a decisão é do ``tick``."""
        now = self.ports.now()
        if listeners == 0:
            if self.empty_since is None:
                self.empty_since = now
            self.listening_since = None
        else:
            if self.listening_since is None:
                self.listening_since = now
            self.empty_since = None

    async def tick(self) -> None:
        """Avalia pausa e retomada por presença e pelo dono, e reconfere o direito de tempos em tempos. Um passo por vez por runner."""
        async with self._tick_lock:
            await self._tick()

    async def _tick(self) -> None:
        if self._stopped or self.phase in (Phase.OFF, Phase.CONNECTING, Phase.RECONNECTING):
            return
        now = self.ports.now()
        if self._last_verdict is None or now - self._last_verdict >= VERDICT_EVERY_S:
            verdict = (
                await self._verdict()
            )  # revogação ou desligamento por fora param quem toca para ouvintes e nunca pausa
            if self._stopped:
                return
            if verdict is not None and verdict is not Allowed.YES:
                await self._shutdown(verdict)
                return
        if self.phase is Phase.STANDBY:
            return  # esperando a estação: nada a pausar nem retomar
        if self.ports.paused_all():
            if self.phase is not Phase.PAUSED_OWNER:
                await self.ports.stop_stream()
                self._set(Phase.PAUSED_OWNER)
            return
        if self.phase is Phase.PAUSED_ADMIN:
            return  # só o botão do painel retoma
        if self.phase is Phase.PAUSED_OWNER:
            await self.limits.resumed(self.ports, self._resume_from_owner)  # fila global: 2 por vez, 1 s entre elas
            return
        if self.phase is Phase.PLAYING and should_pause(self.empty_since, now):
            await self.ports.stop_stream()
            self._set(Phase.PAUSED_PRESENCE)
        elif self.phase is Phase.PAUSED_PRESENCE and should_resume(self.listening_since, now):
            await self._resume_by_presence()

    # ------------------------------------------------------------------ botões do painel da call (R-6: quem chama já conferiu manage_guild)

    async def set_admin_pause(self, paused: bool) -> bool:
        """Pausa ou retoma pelo painel. Devolve ``True`` se mudou algo. Retomar passa pela fila global como qualquer retomada."""
        async with self._tick_lock:
            if self._stopped or paused == self.admin_paused:
                return False
            self.admin_paused = paused
            if paused:
                if self.phase in (Phase.PLAYING, Phase.PAUSED_PRESENCE):
                    await self.ports.stop_stream()
                    self._set(Phase.PAUSED_ADMIN)
                return True
            if self.phase is Phase.PAUSED_ADMIN:
                await self.limits.resumed(
                    self.ports, self._resume_from_owner
                )  # mesma conferência: direito, ouvintes e pausa do dono
            return True

    async def skip(self) -> bool:
        """ "Próxima": só tocando e no máximo uma a cada ``SKIP_COOLDOWN_S``. Devolve ``True`` se pulou."""
        now = self.ports.now()
        if self._stopped or self.phase is not Phase.PLAYING:
            return False
        if self._last_skip is not None and now - self._last_skip < SKIP_COOLDOWN_S:
            return False
        self._last_skip = now
        await self.ports.skip_track()
        return True

    async def _resume_from_owner(self) -> None:
        verdict = await self._verdict()
        if verdict is None or self._stopped:
            return  # sem conferir não retoma; o próximo passo tenta de novo
        if verdict is not Allowed.YES:
            await self._shutdown(verdict)
            return
        if self.ports.listeners() == 0:
            self.empty_since = self.ports.now()
            self._set(Phase.PAUSED_PRESENCE)
            return
        await self._play()

    async def _resume_by_presence(self) -> None:
        async with self.limits.presence:
            verdict = await self._verdict()
            if verdict is None or self._stopped:
                return
            if verdict is not Allowed.YES:
                await self._shutdown(verdict)
                return
            await self._play()
