"""``PlayerControlService``: a única porta que decide e executa as ações do player para comando, botão, painel e Activity.

Recebe um ``Actor`` e valores; devolve ``Done``, ``Voted`` ou ``Refused`` (``results``). Tudo que protege a call mora aqui (tabela
I1b do contrato): a pessoa na call do bot que toca e o gateway dele de pé, uma ação por membro por vez, o ``control_lock`` (espera
``LOCK_WAIT_S``, depois ``busy``), as expectativas, a trava de palco, a espera do YouTube, o intervalo por membro e as regras de quem
pode (``authority``). Os cogs só escrevem as mensagens: ``announce`` é chamado com o resultado depois da decisão e antes do efeito, e
a call e a música são conferidas de novo entre os dois. ``on_wait`` só é chamado com o lock ocupado (é onde o cog adia a resposta).

``expected_track``: a música que a pessoa viu ao pedir; ``None`` = nenhuma tocava.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Iterable, Optional
from weakref import WeakValueDictionary

import disnake
from disnake.ext import commands

from empiremuse.player import effects
from empiremuse.player.authority import (
    Door,
    EndAction,
    Standing,
    control_power,
    end_door,
    may_name_dj,
    near_end,
    radio_back,
    real_dj,
    seek_door,
)
from empiremuse.player.call import (
    Call,
    Place,
    add_dj,
    bot_channel,
    call_has_dj,
    look,
    others_in_queue,
    read_guild_data,
    read_standing,
    resolve_call,
)
from empiremuse.player.control_lock import LockBusy, OnWait
from empiremuse.player.enqueue import EnqueueOps
from empiremuse.player.next_state import state_after
from empiremuse.player.preparing import Preparing
from empiremuse.player.queue_ops import QueueOps, confirm_leaving
from empiremuse.player.radio_ops import RadioOps
from empiremuse.player.requests import Asking, RequestOps
from empiremuse.player.results import Actor, Done, Refused, Result, Voted
from empiremuse.player.votes import back_target, call_listeners, leave_repeat, nothing_before, repeat_undo
from empiremuse.rules.skip_vote import SongVotes, cast, eligible_voters, recount, reopen, tally
from empiremuse.serialization.session import MAX_DJ

if TYPE_CHECKING:
    from empiremuse.utils.client import BotPool

logger = logging.getLogger(__name__)

LOCK_WAIT_S = 2.0
BUCKETS = {
    "end": (6, 12),  # pular algumas seguidas é uso normal; vários cliques rápidos ainda param aqui
    "pause": (4, 8),  # pausar e voltar duas vezes seguidas
    "seek": (4, 10),
    "loop": (3, 5),
    "autoplay": (2, 15),
    "queue": (2, 15),
    "enqueue": (3, 12),
}
SERVER_BUCKETS = frozenset({"queue"})  # um contador por servidor, não por pessoa
SCREENS = frozenset({"panel", "activity"})  # quem age por aqui não redesenha a mensagem do player, como o cog faz
VOTE_ORDER = (EndAction.STOP, EndAction.SKIP, EndAction.BACK)

Announce = Optional[Callable[[Result], Awaitable[Any]]]
Effect = Callable[[], Awaitable[Any]]


@dataclass(frozen=True)
class Spec:
    """O que a operação precisa (tabela I1b): música tocando, trava de palco, espera do YouTube, ``player.locked`` e o intervalo.
    ``on_song``: age sobre a música que a pessoa viu (``T`` na tabela I1). ``bot_away``: vale com o bot fora da call. ``dj_any_song``: o
    pedido já aceito de um DJ de verdade não depende mais da música."""

    needs_song: bool = True
    stage: bool = False
    youtube: bool = False
    locked: bool = False
    bucket: Optional[str] = None
    on_song: bool = True
    bot_away: bool = False
    dj_any_song: bool = False


SPECS = {
    "vote_skip": Spec(stage=True, locked=True),
    "skip": Spec(stage=True, youtube=True, locked=True, bucket="end"),
    "queue_jump": Spec(stage=True, youtube=True, locked=True, bucket="end"),
    "back": Spec(needs_song=False, stage=True, locked=True, bucket="end"),
    "pause": Spec(bucket="pause"),
    "resume": Spec(bucket="pause"),
    "seek": Spec(stage=True, locked=True, bucket="seek"),
    "loop": Spec(bucket="loop"),
    "autoplay": Spec(needs_song=False, bucket="autoplay", on_song=False),
    "volume": Spec(on_song=False),  # o intervalo do volume fica no cog (exceção da tabela I1b)
    "stop": Spec(needs_song=False, bot_away=True, dj_any_song=True),
    "name_dj": Spec(needs_song=False, on_song=False),
    "enqueue": Spec(needs_song=False, bucket="enqueue", on_song=False),  # palco e carregamento: só o "tocar agora"
    "queue_remove": Spec(needs_song=False, on_song=False),
    "queue_shuffle": Spec(needs_song=False, bucket="queue", on_song=False),
    "queue_clear": Spec(needs_song=False, locked=True, bucket="queue", on_song=False),
    # o intervalo destas fica no cog (exceção da tabela I1b)
    "queue_move": Spec(needs_song=False, locked=True, on_song=False),
    "queue_rotate": Spec(needs_song=False, locked=True, on_song=False),
    "queue_reverse": Spec(needs_song=False, on_song=False),
    "queue_undo": Spec(needs_song=False, locked=True, on_song=False),
    "request_decide": Spec(needs_song=False, on_song=False),  # o intervalo é o das ações, na API (tabela I2)
}
PASSED_TEXT = {
    EndAction.SKIP: "legacy.skip.vote_passed",
    EndAction.BACK: "legacy.skip.vote_passed_back",
    EndAction.STOP: "legacy.skip.vote_passed_stop",
}


@dataclass
class Ctx:
    call: Call
    place: Place
    actor: Actor
    spec: Spec
    standing: Standing
    has_dj: bool
    guild_data: Any
    track_id: Optional[str]
    on_song: bool  # a ação perde o sentido se a música mudar durante a resposta
    radio_epoch: int  # a rádio de quando a ação foi aceita: duas rádios ainda sem música têm o mesmo ``track_id``
    # algo no player mudou (a fila, a rádio, um voto): quem ouve as mudanças é avisado, também se o resto falhou ou foi recusado
    acted: bool = False
    dj_granted: bool = False
    fields: dict[str, Any] = field(default_factory=dict)
    take_back: Optional[Callable[[], None]] = None  # tira da fila o que este pedido pôs, se o bot não entrar na call

    @property
    def player(self) -> Any:
        return self.call.player


def track_id_of(player: Any) -> Optional[str]:
    current = getattr(player, "current", None)
    return current.unique_id if current is not None else None


def youtube_wait(player: Any, bot: Any) -> int:
    """Segundos que faltam da espera depois de uma música do YouTube começar (0 sem espera)."""
    current, started = player.current, getattr(player, "start_time", None)
    if current is None or started is None or current.info.get("sourceName") != "youtube":
        return 0
    elapsed = (disnake.utils.utcnow() - started).total_seconds()
    limit = bot.config["YOUTUBE_TRACK_COOLDOWN"]
    return limit - int(elapsed) if elapsed < limit else 0


def in_radio(player: Any) -> bool:
    return getattr(player, "radio_mode", None) is not None


def nothing_on(player: Any) -> bool:
    """Sem música, sem fila e fora do modo rádio (a rádio que ainda abre já conta como tocando): parar não tira nada de ninguém."""
    return player.current is None and not player.queue and not in_radio(player)


class PlayerControlService(QueueOps, EnqueueOps, RadioOps, RequestOps):
    def __init__(
        self,
        pool: BotPool,
        *,
        now: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self.pool = pool
        self.now = now
        self.wall = wall
        self.sleep = sleep
        self._in_flight: set[tuple[int, int]] = set()
        self._asking: set[Asking] = set()
        self._creating: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()  # some quando ninguém a usa
        self.preparing = Preparing(now, self.creating)
        self._buckets: dict[tuple[str, int, int], tuple[commands.Cooldown, float]] = {}  # (intervalo, quando expira)
        self._entering: set[tuple[int, int]] = set()  # (servidor, pessoa) que acabou de entrar numa call
        self._tasks: set[asyncio.Task] = set()
        self._closed = False
        self._listeners: list[Callable[[], Any]] = []

    def open_activity(self, guild_id: int, user_id: int) -> None:
        """Uma tentativa por abertura, sem esperar pela entrada para responder à Activity."""
        from empiremuse.player.activity import join_activity

        if not self._closed:
            self._run(join_activity(self, guild_id, user_id))

    def entered_call(self, guild_id: int, user_id: int) -> None:
        """Alguém entrou numa call, visto por um dos bots: com a Activity deste servidor aberta, o bot tenta entrar, uma vez por entrada."""
        from empiremuse.player.activity import join_after_entry

        key, activity = (guild_id, user_id), getattr(self.pool, "activity_instances", None)
        if self._closed or activity is None or key in self._entering or not activity.has_session(guild_id, user_id):
            return
        self._entering.add(key)
        self._run(join_after_entry(self, guild_id, user_id))

    def _run(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def aclose(self) -> None:
        """No encerramento, antes de os bots fecharem: cancela e espera as tarefas que ninguém mais espera, e nenhuma outra começa (uma
        cancelada com o lock na mão deixaria uma recontagem no lugar dela)."""
        self._closed = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, self.preparing.aclose(), return_exceptions=True)

    def add_change_listener(self, listener: Callable[[], Any]) -> None:
        """``listener`` é chamado, sem argumentos, depois de cada ação ou voto que mudou um player, com o lock dele já livre."""
        self._listeners = [*self._listeners, listener]

    def _changed(self) -> None:
        for listener in self._listeners:
            try:
                listener()
            except Exception:  # noqa: BLE001 - a ação já foi feita: quem ouve não a desfaz nem cala os outros
                logger.exception("Falha ao avisar a mudança do player")

    # ------------------------------------------------------------------ portas

    async def _guarded(
        self,
        actor: Actor,
        op: str,
        body: Callable[[Ctx], Awaitable[Result]],
        *,
        expected_track: Optional[str] = None,
        expected_queue: Optional[str] = None,
        on_wait: OnWait = None,
        found: Optional[Call | str] = None,
    ) -> Result:
        """Tudo o que uma ação confere antes de ``body``, com o lock."""
        spec = SPECS[op]
        found = found or resolve_call(
            self.pool, actor.user_id, actor.guild_id, bot_id=actor.bot_id, bot_away=spec.bot_away
        )
        if isinstance(found, str):
            return Refused(found)
        key = (found.guild_id, actor.user_id)
        if key in self._in_flight:
            return Refused("busy", {"reason": "in_flight"})
        self._in_flight.add(key)
        ctx: Ctx | Refused | None = None
        try:
            async with self._hold(found.player, on_wait):
                ctx = await self._inside(found, actor, spec, expected_track, expected_queue)
                if isinstance(ctx, Refused):
                    return ctx
                result = await body(ctx)  # se levantar, ``ctx.acted`` diz se o efeito chegou a ser feito
                ctx.acted = ctx.acted or isinstance(result, (Done, Voted))
                return result
        except LockBusy:
            return Refused("busy", {"reason": "lock"})
        finally:
            self._in_flight.discard(key)
            if isinstance(ctx, Ctx) and ctx.acted:
                if actor.surface in SCREENS:
                    found.player.update = True
                self._changed()

    @asynccontextmanager
    async def _hold(self, player: Any, on_wait: OnWait = None) -> AsyncIterator[None]:
        """A única forma de segurar o ``control_lock``: quem o deixa livre manda refazer a conta de votos que ficou pendente, numa tarefa
        própria, nunca dentro do pedido de quem o segurava."""
        lock = player.control_lock
        try:
            async with lock.hold(LOCK_WAIT_S, on_wait):
                yield
        finally:
            if lock.recount_pending and not lock.busy and not self._closed:
                lock.recount_pending = False
                task = asyncio.get_running_loop().create_task(self._settle_later(player))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

    async def _inside(
        self,
        call: Call,
        actor: Actor,
        spec: Spec,
        expected_track: Optional[str],
        expected_queue: Optional[str],
    ) -> Ctx | Refused:
        place = self._as_seen(call, actor, spec, expected_track, expected_queue)
        if isinstance(place, Refused):
            return place
        try:
            guild_data = await read_guild_data(call.bot, call.guild_id)
        except TimeoutError:
            return Refused("bot_unavailable")  # banco lento: nada foi feito, e o lock não fica preso à espera dele
        # de novo, contra o que a pessoa viu: tudo pode ter mudado enquanto o servidor era lido
        place = self._as_seen(call, actor, replace(spec, on_song=False), None, expected_queue)
        if isinstance(place, Refused):
            return place
        player = call.player
        standing = read_standing(place.member, player, place.channel, guild_data)
        any_song = not spec.on_song or (spec.dj_any_song and real_dj(standing))
        if not any_song and track_id_of(player) != expected_track:
            return Refused("track_changed", {"track_id": track_id_of(player)})
        has_dj = call_has_dj(player, place.channel)
        return Ctx(
            call,
            place,
            actor,
            spec,
            standing,
            has_dj,
            guild_data,
            track_id_of(player),
            spec.on_song,
            player.radio_epoch,
        )

    @staticmethod
    def _as_seen(
        call: Call, actor: Actor, spec: Spec, expected_track: Optional[str], expected_queue: Optional[str]
    ) -> Place | Refused:
        """A pessoa ainda está na call, e a música, a fila e o player estão como ela viu?"""
        player = call.player
        place = look(call, actor.user_id)
        if isinstance(place, str):
            return Refused(place)
        if spec.needs_song and player.current is None:
            return Refused("nothing_playing")
        if spec.on_song and track_id_of(player) != expected_track:
            return Refused("track_changed", {"track_id": track_id_of(player)})
        if expected_queue is not None and player.queue.version != expected_queue:
            return Refused("queue_changed", {"queue_version": player.queue.version})
        if spec.locked and player.locked:
            return Refused("busy", {"reason": "loading"})
        return place

    async def _admit(self, ctx: Ctx) -> Optional[Refused]:
        """Depois das regras de quem pode e antes do efeito: trava de palco, espera do YouTube e o intervalo (como hoje)."""
        from empiremuse.utils.music.checks import voice_status_lock_remaining

        spec, player = ctx.spec, ctx.player
        if spec.stage or spec.youtube:
            owner = await ctx.call.bot.is_owner(ctx.place.member)
            if spec.stage and not owner and (remaining := voice_status_lock_remaining(player, ctx.place.channel)) > 0:
                return Refused("stage_locked", {"retry_after": remaining})
            if spec.youtube and not owner and (remaining := youtube_wait(player, ctx.call.bot)) > 0:
                return Refused("cooldown", {"reason": "youtube", "retry_after": remaining})
        if refused := self._moved_on(ctx):
            return refused  # mudou enquanto o servidor e o dono eram lidos: nada é gasto, dito nem votado na música seguinte
        return self._spend(spec.bucket, ctx) if spec.bucket is not None else None

    def _spend(self, name: str, ctx: Ctx) -> Optional[Refused]:
        rate, per = BUCKETS[name]
        now, key = self.now(), (name, ctx.call.guild_id, 0 if name in SERVER_BUCKETS else ctx.actor.user_id)
        self._buckets = {k: kept for k, kept in self._buckets.items() if kept[1] > now}
        bucket, until = self._buckets.get(key) or (commands.Cooldown(rate, per), 0.0)
        if retry := bucket.update_rate_limit(now):
            return Refused("cooldown", {"retry_after": retry, "rate": rate, "per": per})
        self._buckets[key] = (bucket, max(until, now + per))
        return None

    # ------------------------------------------------------------------ responder e agir

    def _done(self, ctx: Ctx, dj_granted: bool = False) -> Done:
        return Done(dj_granted=dj_granted, fields=dict(ctx.fields), **state_after(ctx))

    def _moved_on(self, ctx: Ctx) -> Optional[Refused]:
        """A pessoa saiu, o bot caiu ou a música mudou desde a decisão?"""
        place = look(ctx.call, ctx.actor.user_id)
        if isinstance(place, str):
            return Refused(place)
        if ctx.on_song and track_id_of(ctx.player) != ctx.track_id:
            return Refused("track_changed", {"track_id": track_id_of(ctx.player)})
        return None

    async def _answer_then(
        self, ctx: Ctx, announce: Announce, result: Result, effect: Effect, *, promote: bool = False
    ) -> Optional[Refused]:
        """Responde, confere a call e a música de novo e só então faz o efeito: uma música que acabou durante a resposta nunca custa a
        próxima. Uma resposta que falhou não segura o efeito já decidido nem a promoção que vem com ele. O efeito que descobre que não
        vale mais devolve a recusa, sem ter mudado nada."""
        refused: Optional[Refused] = None
        try:
            if announce is not None:
                await announce(result)
        finally:
            refused = self._moved_on(ctx)
            if refused is None:
                outcome = await effect()
                refused = outcome if isinstance(outcome, Refused) else None
                ctx.acted = ctx.acted or refused is None
            if refused is None and promote:
                player = ctx.player
                ctx.dj_granted = add_dj(
                    player, ctx.actor.user_id, bot_channel(player.bot, player.guild_id) or player.last_channel
                )
        return refused

    async def _commit(self, ctx: Ctx, announce: Announce, effect: Effect, *, promote: bool = False) -> Result:
        """A ação foi aceita: só depois de feita quem agiu numa call sem DJ entra em ``player.dj`` (ler nunca promove)."""
        if refused := await self._admit(ctx):
            return refused
        answer = self._done(ctx)
        if refused := await self._answer_then(ctx, announce, answer, effect, promote=promote):
            return refused
        return self._done(ctx, dj_granted=ctx.dj_granted)

    async def _dj_rule(self, ctx: Ctx, announce: Announce, effect: Effect, *, may_promote: bool = True) -> Result:
        power = control_power(ctx.standing, call_has_dj=ctx.has_dj)
        if not power.allowed:
            return Refused("forbidden", {"reason": "restricted"})
        return await self._commit(ctx, announce, effect, promote=may_promote and power.would_promote)

    async def _end_or_vote(self, ctx: Ctx, action: EndAction, door: Door, announce: Announce, ui: Any) -> Result:
        if door is Door.FORBID:
            return Refused("forbidden", {"reason": "not_dj"})
        if door is Door.VOTE:
            if refused := await self._admit(ctx):
                return refused
            return await self._vote(ctx, action, announce)
        return await self._commit(ctx, announce, lambda: self._end_for(ctx, action, ui))

    async def _end_for(self, ctx: Ctx, action: EndAction, ui: Any) -> Optional[Refused]:
        """O efeito direto de uma pessoa, conferido depois da resposta. Parar só vale enquanto a fila não tem música de outra pessoa:
        se entrou uma durante a resposta, quem não é DJ precisa da votação."""
        if action is EndAction.STOP and not real_dj(ctx.standing) and ctx.call.channel_id is not None:
            if others_in_queue(ctx.player, ctx.actor.user_id):
                return Refused("queue_changed", {"queue_version": ctx.player.queue.version, "reason": "vote_needed"})
        return await self._end_current(ctx.player, action, ui, ctx)

    async def _end_current(
        self, player: Any, action: EndAction, ui: Any = None, ctx: Optional[Ctx] = None
    ) -> Optional[Refused]:
        """A única saída de uma pessoa que termina a música ou o player. O ``back`` no modo rádio para a rádio aqui, já decidido; se a
        anterior sumiu desde a decisão, ele recomeça a música (ou, sem uma que recomece, só zera os votos). ``ctx``: quem agiu, que
        precisa estar na call quando a rádio para; ``None`` na votação que passou."""
        if action is EndAction.BACK and nothing_before(player):
            if player.current is None or in_radio(player):
                player.votes = SongVotes()
            else:
                await effects.restart(player)
            return None
        if action is EndAction.BACK and in_radio(player):
            if refused := await self._leave_radio(player, track_id_of(player) if ctx is None else ctx.track_id, ctx):
                return refused
            if player.is_closing:
                return None
        if action is EndAction.SKIP and (ctx is None or (real_dj(ctx.standing) and not ctx.standing.requester)):
            player.refuse_current()  # a call não quis: o voto que passou, ou o DJ na música de outra pessoa ou do bot
        await effects.end_current(player, action, ui)
        return None

    async def _leave_radio(self, player: Any, track_id: Optional[str], ctx: Optional[Ctx] = None) -> Optional[Refused]:
        """Para a rádio do ``back``. Depois da espera do lock dela, quem agiu (``ctx``) ainda está na call e ainda toca ``track_id``, a
        música pedida ou votada, na mesma rádio; senão, nada muda e volta a recusa."""
        refusals: list[Refused] = []
        epoch = (
            ctx.radio_epoch if ctx is not None else player.radio_epoch
        )  # os votos de outra rádio já foram zerados na troca

        def still_valid() -> bool:
            place = look(ctx.call, ctx.actor.user_id) if ctx is not None else None
            if isinstance(place, str):
                refusals.append(Refused(place))
            elif track_id_of(player) != track_id or player.radio_epoch != epoch:
                refusals.append(Refused("track_changed", {"track_id": track_id_of(player)}))
            return not refusals

        await self.pool.radio.jukebox.leave_for_back(player, still_valid)
        return refusals[0] if refusals else None

    # ------------------------------------------------------------------ votação

    async def _vote(self, ctx: Ctx, action: EndAction, announce: Announce) -> Result:
        player = ctx.player
        listeners = call_listeners(player)
        if listeners is None:
            return Refused("bot_unavailable")
        # sem música os votos continuam na que eles já tinham (o player se recupera), senão na vazia
        track_id = track_id_of(player) or player.votes.track_id
        result = cast(player.votes, track_id, action, ctx.actor.user_id, eligible_voters(listeners))
        player.votes = result.votes
        if result.over:
            return Refused("already_voted", {"reason": "closed"})
        if not result.allowed:
            return Refused("forbidden", {"reason": "not_eligible"})
        if result.repeated and not result.passed:
            return Refused("already_voted")
        voted = Voted(action.value, result.given, result.needed, result.passed)
        undo: Callable[[], None] = lambda: None
        if result.passed and action is EndAction.SKIP:
            undo = repeat_undo(player, track_id)
            leave_repeat(player, track_id)  # já decidido: se a música acabar durante a resposta, ela não volta
        changed: Optional[Result] = None
        try:
            if announce is not None:
                await announce(voted)
        finally:
            if result.passed:
                changed = await self._after_pass(player, action, result.votes, undo)
            ctx.acted = True
        answer = changed or voted
        return replace(answer, **state_after(ctx)) if isinstance(answer, Voted) else answer

    async def _after_pass(
        self, player: Any, action: EndAction, passed: SongVotes, undo: Callable[[], None]
    ) -> Optional[Result]:
        """A votação passou: depois da resposta, refaz a conta com quem está na call agora; ainda basta = faz a ação. O que mudou a
        resposta (faltam votos de novo, ou a música votada acabou), ou ``None``. Sem a ação, ``undo`` devolve a repetição tirada."""
        same_song = player.votes.track_id == passed.track_id
        votes = reopen(player.votes if same_song else passed)
        listeners = call_listeners(player)
        eligible = eligible_voters(listeners or ())
        if listeners is not None:
            votes = recount(votes, votes.track_id, eligible)
        if same_song:
            player.votes = votes
        if listeners is None or player.is_closing:
            undo()
            return None  # o bot saiu da call: a próxima conta decide
        count = tally(votes, action, eligible)
        if not count.passed:
            undo()
            return Voted(action.value, count.given, count.needed)
        if self._can_act(player, action, votes.track_id):
            return await self._finish_vote(player, action, votes.track_id)
        if player.current is not None and track_id_of(player) != votes.track_id:
            return Refused("track_changed", {"track_id": track_id_of(player)})
        return None

    @staticmethod
    def _can_act(player: Any, action: EndAction, track_id: str) -> bool:
        """Uma votação que passou age agora? ``stop`` sempre. ``skip`` e ``back`` só na música votada, com o player livre; sem música, só o
        ``back`` votado sem música nenhuma (com o id guardado, os dois esperam aquela música voltar)."""
        if action is EndAction.STOP:
            return True
        if player.locked:
            return False
        if player.current is None:
            return action is EndAction.BACK and not track_id
        return player.current.unique_id == track_id

    async def _settle_locked(self, player: Any) -> None:
        if player.is_closing or not player.votes.ballots:
            return
        listeners = call_listeners(player)
        if listeners is None:
            return
        track_id = track_id_of(player) or player.votes.track_id
        eligible = eligible_voters(listeners)
        player.votes = recount(player.votes, track_id, eligible)
        for action in VOTE_ORDER:
            if tally(player.votes, action, eligible).passed and self._can_act(player, action, track_id):
                await self._finish_vote(player, action, track_id)
                return

    async def _finish_vote(self, player: Any, action: EndAction, track_id: str) -> Optional[Refused]:
        if action is EndAction.SKIP and not leave_repeat(player, track_id):
            return None
        if action is EndAction.BACK and in_radio(player) and not nothing_before(player):
            # antes de zerar os votos e dizer que passou: a rádio votada pode ter dado lugar a outra
            if refused := await self._leave_radio(player, track_id or None):
                return refused
            if player.is_closing:
                return None
        player.votes = SongVotes()
        if action is not EndAction.BACK or not nothing_before(player):
            player.set_command_log(emoji="⏭️", text=player.tr(PASSED_TEXT[action]))
        return await self._end_current(player, action)

    async def settle(self, player: Any) -> None:
        """Entrar, sair, ensurdecer ou uma música começar mudam quem vota: refaz a conta e faz a ação que passou. Com uma ação em
        curso, a conta fica para depois dela (``_hold``)."""
        if player.control_lock.busy:
            player.control_lock.recount_pending = True
            return
        before = player.votes
        async with self._hold(player):
            await self._settle_locked(player)
        if player.votes != before:
            self._changed()

    async def settle_all(self, players: Iterable[Any]) -> None:
        """O shard voltou: refaz a conta de cada player com votos abertos. A falha de um vai ao log e não segura os outros."""
        await asyncio.gather(*(self._settle_later(player) for player in players if player.votes.ballots))

    async def _settle_later(self, player: Any) -> None:
        try:
            await self.settle(player)
        except Exception:  # noqa: BLE001 - ninguém espera esta tarefa: o erro vai ao log
            logger.exception("Falha ao refazer a conta dos votos")

    # ------------------------------------------------------------------ operações

    async def vote_skip(
        self, actor: Actor, *, expected_track: Optional[str], announce: Announce = None, on_wait: OnWait = None
    ) -> Result:
        async def body(ctx: Ctx) -> Result:
            if refused := await self._admit(ctx):
                return refused
            return await self._vote(ctx, EndAction.SKIP, announce)

        return await self._guarded(actor, "vote_skip", body, expected_track=expected_track, on_wait=on_wait)

    async def skip(
        self,
        actor: Actor,
        *,
        expected_track: Optional[str],
        announce: Announce = None,
        on_wait: OnWait = None,
        ui: Any = None,
    ) -> Result:
        async def body(ctx: Ctx) -> Result:
            ctx.fields["track"] = ctx.player.current
            door = end_door(EndAction.SKIP, ctx.standing, others_in_queue=False)
            return await self._end_or_vote(ctx, EndAction.SKIP, door, announce, ui)

        return await self._guarded(actor, "skip", body, expected_track=expected_track, on_wait=on_wait)

    async def queue_jump(
        self,
        actor: Actor,
        track_id: str,
        *,
        expected_track: Optional[str],
        expected_queue: Optional[str] = None,
        play_only: bool = False,
        announce: Announce = None,
        on_wait: OnWait = None,
        ui: Any = None,
    ) -> Result:
        async def body(ctx: Ctx) -> Result:
            if not real_dj(ctx.standing):
                return Refused("forbidden", {"reason": "not_dj"})
            found = effects.find_in_queue(ctx.player, track_id)
            if found is None:
                return Refused("queue_changed", {"queue_version": ctx.player.queue.version})
            ctx.fields["track"] = found[0]

            async def effect() -> Optional[Refused]:
                again = effects.find_in_queue(ctx.player, track_id)  # a fila pode ter mudado durante a resposta
                if again is None:
                    return Refused("queue_changed", {"queue_version": ctx.player.queue.version})
                await effects.jump(ctx.player, again, play_only, ui)
                return None

            return await self._commit(ctx, announce, effect)

        return await self._guarded(
            actor, "queue_jump", body, expected_track=expected_track, expected_queue=expected_queue, on_wait=on_wait
        )

    async def back(
        self,
        actor: Actor,
        *,
        expected_track: Optional[str],
        expected_queue: Optional[str] = None,
        leave_radio: bool = False,
        announce: Announce = None,
        on_wait: OnWait = None,
        ui: Any = None,
    ) -> Result:
        async def body(ctx: Ctx) -> Result:
            player, radio = ctx.player, in_radio(ctx.player)
            if nothing_before(player):
                if radio or player.current is None:
                    return Refused("nothing_playing", {"reason": "no_previous"})  # no ao vivo não há música anterior
                ctx.fields["restart"] = True  # recomeçar não termina a música: regra de DJ
                return await self._dj_rule(ctx, announce, lambda: effects.restart(player))
            door = end_door(EndAction.BACK, ctx.standing, others_in_queue=False)
            if radio and (
                refused := radio_back(
                    ctx.standing,
                    door,
                    playing=ctx.track_id is not None,
                    queued=bool(player.queue),
                    leave_radio=leave_radio,
                )
            ):
                return confirm_leaving(player) if refused.code == "radio_confirm_required" else refused
            ctx.fields["track"] = back_target(player)
            return await self._end_or_vote(ctx, EndAction.BACK, door, announce, ui)

        return await self._guarded(
            actor, "back", body, expected_track=expected_track, expected_queue=expected_queue, on_wait=on_wait
        )

    async def stop(
        self,
        actor: Actor,
        *,
        expected_track: Optional[str],
        announce: Announce = None,
        on_wait: OnWait = None,
        ui: Any = None,
    ) -> Result:
        async def body(ctx: Ctx) -> Result:
            player = ctx.player
            away = ctx.call.channel_id is None  # o bot fora da call: regra de DJ, sem voto e sem promoção
            if away or nothing_on(player):
                ctx.on_song = not (away or real_dj(ctx.standing))
                return await self._dj_rule(
                    ctx, announce, lambda: self._end_for(ctx, EndAction.STOP, ui), may_promote=not away
                )
            ctx.on_song = not real_dj(ctx.standing)  # o DJ para o player, seja qual for a música
            alone = not others_in_queue(player, ctx.actor.user_id)  # lido de novo dentro do lock
            door = end_door(EndAction.STOP, ctx.standing, others_in_queue=not alone)
            return await self._end_or_vote(ctx, EndAction.STOP, door, announce, ui)

        return await self._guarded(actor, "stop", body, expected_track=expected_track, on_wait=on_wait)

    async def seek(
        self,
        actor: Actor,
        position_ms: int,
        *,
        expected_track: Optional[str],
        announce: Announce = None,
        on_wait: OnWait = None,
    ) -> Result:
        async def body(ctx: Ctx) -> Result:
            player, current = ctx.player, ctx.player.current
            if current.is_stream:
                return Refused("not_seekable")
            position = max(0, position_ms)
            ending = position > player.position and near_end(position, current.duration)
            door = seek_door(ctx.standing, near_end=ending, call_has_dj=ctx.has_dj)
            ctx.fields.update(position_ms=position, forward=position > player.position)
            if door is Door.FORBID:
                return Refused("forbidden", {"reason": "restricted"})
            if door is Door.VOTE:
                if refused := await self._admit(ctx):
                    return refused
                return await self._vote(ctx, EndAction.SKIP, announce)
            own = real_dj(ctx.standing) or ctx.standing.requester
            promote = not own and control_power(ctx.standing, call_has_dj=ctx.has_dj).would_promote
            return await self._commit(ctx, announce, lambda: effects.seek_to(player, position), promote=promote)

        return await self._guarded(actor, "seek", body, expected_track=expected_track, on_wait=on_wait)

    async def pause(
        self, actor: Actor, *, expected_track: Optional[str], announce: Announce = None, on_wait: OnWait = None
    ) -> Result:
        return await self._set_pause(actor, "pause", expected_track, announce, on_wait)

    async def resume(
        self, actor: Actor, *, expected_track: Optional[str], announce: Announce = None, on_wait: OnWait = None
    ) -> Result:
        return await self._set_pause(actor, "resume", expected_track, announce, on_wait)

    async def _set_pause(
        self, actor: Actor, op: str, expected_track: Optional[str], announce: Announce, on_wait: OnWait
    ) -> Result:
        pause = op == "pause"

        async def effect(player: Any) -> None:
            await player.set_pause(pause)
            if not pause and in_radio(player):
                await self.pool.radio.jukebox.resume_live(player)  # ao retomar, toca o ao vivo de agora

        async def body(ctx: Ctx) -> Result:
            if bool(ctx.player.paused) is pause:
                return Refused("unchanged", {"reason": "already_paused" if pause else "not_paused"})
            return await self._dj_rule(ctx, announce, lambda: effect(ctx.player))

        return await self._guarded(actor, op, body, expected_track=expected_track, on_wait=on_wait)

    async def volume(self, actor: Actor, value: int, *, announce: Announce = None, on_wait: OnWait = None) -> Result:
        async def body(ctx: Ctx) -> Result:
            if value != 0 and not 4 < value < 151:  # 0 silencia a call
                return Refused("out_of_range")
            return await self._dj_rule(ctx, announce, lambda: ctx.player.set_volume(value))

        return await self._guarded(actor, "volume", body, on_wait=on_wait)

    async def loop(
        self,
        actor: Actor,
        mode: str,
        *,
        expected_track: Optional[str],
        announce: Announce = None,
        on_wait: OnWait = None,
    ) -> Result:
        async def body(ctx: Ctx) -> Result:
            player = ctx.player
            if in_radio(player):
                return Refused("radio_active")  # o ao vivo não tem fim
            if mode == player.loop:
                return Refused("unchanged", {"reason": "loop_active"})
            return await self._dj_rule(ctx, announce, lambda: self._set_loop(player, mode))

        return await self._guarded(actor, "loop", body, expected_track=expected_track, on_wait=on_wait)

    @staticmethod
    async def _set_loop(player: Any, mode: str) -> None:
        if mode in ("off", "current"):
            player.current.info["extra"]["track_loops"] = 0
        player.loop = False if mode == "off" else mode
        player.prepare_suggestion()  # sem a repetição, quem escolhe a próxima pode ser o autoplay

    async def autoplay(
        self, actor: Actor, *, on: Optional[bool] = None, announce: Announce = None, on_wait: OnWait = None
    ) -> Result:
        """O autoplay (só estar na call, sem a regra de DJ). ``on`` diz o estado pedido; sem ele (o comando) alterna, e com a estação da
        Jukebox ligada alternar desliga a estação. O estado muda depois da resposta: quem pediu redesenha o player."""

        async def body(ctx: Ctx) -> Result:
            if refused := await self._admit(ctx):
                return refused
            player = ctx.player
            jukebox = getattr(getattr(self.pool, "radio", None), "jukebox", None)
            station = player.station if jukebox else None
            toggled = player.autoplay if station is not None else not player.autoplay
            target = toggled if on is None else on
            ctx.fields.update(station=station.name if station is not None else None, autoplay=target)

            async def change() -> None:
                changed = player.autoplay != target
                player.autoplay = target
                if station is not None and player.station is station:
                    changed = await jukebox.end_station(player) is not None or changed
                if player.current is None and changed:
                    await player.process_next()
                elif changed:
                    player.renew_suggestion()

            return await self._answer_then(ctx, announce, self._done(ctx), change) or self._done(ctx)

        return await self._guarded(actor, "autoplay", body, on_wait=on_wait)

    async def name_dj(self, actor: Actor, user_id: int, *, add: bool, on_wait: OnWait = None) -> Result:
        """``/add_dj`` põe ``user_id`` em ``named_dj``; ``/remove_dj`` tira das duas listas (a nomeada e a automática). Só quem
        ``may_name_dj``. Tirar quem começou o player pede gerenciar servidor, como hoje."""

        async def body(ctx: Ctx) -> Result:
            player = ctx.player
            if not may_name_dj(ctx.standing):
                return Refused("forbidden", {"reason": "not_dj"})
            if add:
                if user_id in player.named_dj:
                    return Refused("unchanged", {"reason": "already_named"})
                if len(player.named_dj) >= MAX_DJ:  # acima disto a sessão do player inteira não seria salva
                    return Refused("unchanged", {"reason": "dj_limit", "limit": MAX_DJ})
                return await self._commit(ctx, None, lambda: self._set_named(player, user_id, True))
            creator = user_id == player.player_creator
            if creator and not ctx.place.member.guild_permissions.manage_guild:
                return Refused("forbidden", {"reason": "creator"})
            if not creator and user_id not in player.named_dj and user_id not in player.dj:
                return Refused("unchanged", {"reason": "not_named"})
            ctx.fields["creator"] = creator
            return await self._commit(ctx, None, lambda: self._set_named(player, user_id, False))

        return await self._guarded(actor, "name_dj", body, on_wait=on_wait)

    @staticmethod
    async def _set_named(player: Any, user_id: int, add: bool) -> None:
        if add:
            player.named_dj.add(user_id)
        else:
            player.named_dj.discard(user_id)
            player.dj.discard(user_id)
            if user_id == player.player_creator:
                player.player_creator = None
        # a sessão é salva já (``PlayerSession``): quem saiu da lista não volta a ela se o bot cair
        player.bot.dispatch("player_dj_list", player)
