"""O estado ao vivo do player numa conexão do painel (contrato do player, núcleo 5 e I3), sem nada do Tornado (``api/stream.py``).

Uma conexão carrega muitas assinaturas (uma por aba), cada uma aberta com o token de sessão da pessoa. O bot decide qual call cada uma vê:
a cada rodada (uma por segundo, ou na hora quando chega algo) e de novo **em cada envio** (sessão, banimento, gateway e a pessoa na call).

Só há um envio por vez, e o próximo quadro só é montado depois que o anterior saiu. Um painel lento atrasa a própria conexão e nunca
acumula quadros na memória: as mudanças do meio viram um ``patch`` só, porque a comparação é com o que foi mandado por último.

A configuração dos servidores é lida do banco fora da rodada, com prazo: uma leitura lenta não atrasa nenhuma outra call.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Optional

from empiremuse.api.session_kinds import PANEL_AND_ACTIVITY, is_session_token, peek_session
from empiremuse.panel.authz import invite_url
from empiremuse.panel.ratelimit import RateLimiter
from empiremuse.panel.sessions import Session, session_hash, sessions_available
from empiremuse.player.call import Call, bot_channel, look, others_in_queue, read_guild_data, resolve_call
from empiremuse.player.results import Actor
from empiremuse.player.snapshot import (
    Scene,
    clock_section,
    common_sections,
    me_section,
    queue_people,
    queue_section,
    read_scene,
    same_clock,
)
from empiremuse.utils.guild_ban import bans_of
from empiremuse.utils.user_ban import user_bans_of

logger = logging.getLogger(__name__)

TICK_S = 1.0
MIN_GAP_S = 0.2  # entre duas rodadas, por mais mudanças que cheguem
RESYNC_EVERY_S = 2.0
ADDING_EVERY_S = 3.0  # a quem não vê um player: pôr uma música na fila traria o bot?
PING_EVERY_S = 25.0
SILENCE_S = 60.0
GUILD_DATA_S = 5.0  # a configuração do servidor (cargos DJ) é relida no máximo a cada tanto
# com pedidos ao DJ ela é relida a cada rodada, e uma leitura mais velha que isto não mostra os dos outros
ROLES_KNOWN_S = 3.0
MAX_LINKS = 4  # o painel usa uma; sobra para a troca de processo
MAX_SUBSCRIPTIONS = 500
MAX_PER_USER = 5
MAX_PER_SESSION = 3
MAX_ANON_REFUSALS = 5_000  # recusas sem pessoa à espera da rodada, uma por aba
MAX_USED_IDS = 5_000  # ids já vistos na conexão, e nenhum abre de novo; no teto ela fecha e o painel abre outra
MAX_IDS_PER_USER, USER_IDS_WINDOW_S = 60, 600  # quantos ids novos cada pessoa gasta: uma só não esgota os da conexão
CLOSE_SESSION, CLOSE_BAD_MESSAGE, CLOSE_TRY_AGAIN = 4401, 1008, 1013

_SUB = re.compile(r"[A-Za-z0-9_-]{22,64}", re.ASCII)  # 128 bits ou mais, sorteado pelo servidor do painel
_REASONS = {
    "bot_unavailable": "bot_offline",
    "ambiguous_call": "moved",
    "no_player": "no_player",
    "not_in_voice": "left_call",
    "bot_not_in_server": "left_call",
    "other_call": "left_call",
}


class LinkClosed(Exception):
    """A conexão acabou; ``code`` é o código de fechamento a mandar."""

    def __init__(self, code: int = CLOSE_TRY_AGAIN) -> None:
        super().__init__(code)
        self.code = code


Send = Callable[[str], Awaitable[Any]]


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def frame(head: dict[str, Any], sections: dict[str, str]) -> str:
    """Um quadro com as seções já serializadas."""
    body = "".join(f',"{name}":{text}' for name, text in sections.items())
    return dumps(head)[:-1] + body + "}"


def detached_fields(ctx: Any, actor: Actor) -> dict[str, Any]:
    """O que acompanha o ``detached``: a prévia do "+" e, sem bot no servidor da sessão, o convite do principal (``None`` se ele não é
    público ou se o servidor está banido, de onde ele sairia ao entrar; a resposta não diz qual)."""
    fields, url = ctx.player_search.queueing(actor), None
    main = ctx.pool.main_bot if fields["queue_refusal"] == "bot_not_in_server" else None
    bans = bans_of(ctx.pool)
    banned = bans is not None and actor.guild_id is not None and bans.is_banned(actor.guild_id)
    if main is not None and not banned and main.appinfo is not None and main.appinfo.bot_public:
        client_id = str(main.application_id or main.user.id)
        url = invite_url(client_id, str(actor.guild_id), ctx.pool.config["INVITE_PERMISSIONS"])
    return {**fields, "invite_url": url}


def detached_reason(code: str, before: Optional[Call] = None, user_id: int = 0) -> str:
    """O motivo do ``detached`` a partir do código de ``resolve_call`` ou, para quem via uma call (``before``), do que mudou nela."""
    if before is None or code in ("bot_unavailable", "ambiguous_call", "bot_not_in_server"):
        return _REASONS[code]
    changed = look(before, user_id)
    if changed != "other_call":
        return _REASONS[changed if isinstance(changed, str) else code]
    guild = before.bot.get_guild(before.guild_id)
    voice = getattr(guild.get_member(user_id), "voice", None)
    return "moved" if getattr(voice, "channel", None) is not None else "left_call"


@dataclass(eq=False)
class Subscription:
    """Uma aba. ``call``: o que ela vê agora; ``told``: o último ``detached`` mandado."""

    sub: str
    session_id: str  # o hash do token; o token não fica guardado
    user_id: int
    guild_id: Optional[int]  # o servidor da Activity; no painel decide a voz vista pelos gateways
    call: Optional[Call] = None
    told: Optional[str] = None
    adding: Optional[dict[str, Any]] = None  # o ``detached_fields`` mandado com ele
    adding_at: float = float("-inf")
    needs_snapshot: bool = False
    snapshot_at: float = float("-inf")
    me: str = ""


@dataclass(eq=False)
class Feed:
    """O que esta conexão já mandou de um player: o texto de cada seção, serializado uma vez para todos que o veem."""

    epoch: str
    seq: int = 0
    sections: dict[str, str] = field(default_factory=dict)
    clock: Any = None
    queue_version: Optional[str] = None
    people: Any = None  # ``queue_people`` da fila mandada
    others: dict[int, bool] = field(default_factory=dict)  # ``others_in_queue`` por pessoa, nesta versão da fila
    guild_data: Any = None
    guild_data_at: float = float("-inf")
    guild_data_read_at: float = float("-inf")  # quando começou a última leitura que deu certo
    guild_data_tried: bool = False  # a primeira leitura acabou, bem ou mal: antes disso nada sai deste player
    guild_data_failed: bool = False  # a última leitura falhou, e isso já foi ao log
    failed: bool = False  # a falha deste player já foi ao log

    def update(self, pool: Any, scene: Scene, now_ms: int) -> dict[str, str]:
        """As seções que mudaram desde a última vez. A fila só é montada quando muda a versão dela ou quem pediu (saiu, trocou
        de nome ou de avatar). Nada é guardado antes de todas estarem prontas: uma que falha não faz as outras contarem como mandadas."""
        player, version = scene.player, scene.player.queue.version
        fresh = {name: dumps(value) for name, value in common_sections(pool, scene).items()}
        clock = clock_section(player, now_ms)
        same = same_clock(self.clock, clock, reported=bool(player.last_update))
        if fresh["track"] != self.sections.get("track") or not same:
            fresh["clock"] = dumps(clock)
        people = queue_people(scene)
        if version != self.queue_version or people != self.people:
            fresh["queue"] = dumps(queue_section(scene))
            self.people = people
        if version != self.queue_version:
            self.queue_version, self.others = version, {}
        if "clock" in fresh:
            self.clock = clock
        changed = {name: text for name, text in fresh.items() if self.sections.get(name) != text}
        if changed:
            self.sections = {**self.sections, **changed}
            self.seq += 1
        return changed

    def person(self, scene: Scene, member: Any, *, roles_known: bool) -> str:
        if member.id not in self.others:
            self.others[member.id] = others_in_queue(scene.player, member.id)
        others = self.others[member.id]
        return dumps(me_section(scene, member, others_in_queue=others, roles_known=roles_known))


class LiveLinks:
    """As conexões abertas do processo. Acima do teto sai a mais antiga (um painel que reiniciou deixa a dele meio aberta)."""

    def __init__(self) -> None:
        self._links: list[LiveLink] = []

    def add(self, link: LiveLink) -> None:
        self._links = [*self._links, link]
        while len(self._links) > MAX_LINKS:
            self._links[0].stop()
            self._links = self._links[1:]

    def discard(self, link: LiveLink) -> None:
        self._links = [kept for kept in self._links if kept is not link]

    def poke(self) -> None:
        """Algo mudou num player: compara agora, sem esperar o próximo segundo."""
        for link in self._links:
            link.wake.set()


class LiveLink:
    def __init__(self, ctx: Any, fingerprint: str, send: Send) -> None:
        self.ctx, self.fingerprint, self._send = ctx, fingerprint, send
        self.wake = asyncio.Event()
        self.pause: Callable[[float], Awaitable[Any]] = asyncio.sleep
        self.subs: dict[str, Subscription] = {}
        self.feeds: dict[Any, Feed] = {}  # por player
        self.reads: dict[Feed, asyncio.Task[None]] = {}  # leituras da configuração em andamento
        self._used: set[str] = set()  # ids já vistos
        self._user_ids = RateLimiter(MAX_IDS_PER_USER, USER_IDS_WINDOW_S, clock=ctx.clock)
        self._sending: Optional[asyncio.Task[Any]] = None
        self._notices: dict[tuple[int, bool], dict[str, dict[str, Any]]] = {}
        self._detached: dict[str, dict[str, Any]] = {}
        self._reused: dict[str, dict[str, Any]] = {}
        self._pong_due = False
        self._stopped: Optional[int] = None
        self._heard_at = self._pinged_at = ctx.clock()

    # ------------------------------------------------------------------ o que chega do painel

    def receive(self, raw: Any) -> None:
        """Uma mensagem do painel. Tipo desconhecido é ignorado (versão mais nova); o que não é um objeto JSON fecha a conexão."""
        self._heard_at = self.ctx.clock()
        try:
            message = json.loads(raw) if isinstance(raw, str) else None
        except ValueError, RecursionError:
            message = None
        if not isinstance(message, dict):
            self.stop(CLOSE_BAD_MESSAGE)
            return
        kind, sub = message.get("type"), message.get("sub")
        if kind == "ping":
            self._pong_due = True
            self.wake.set()
        elif not isinstance(sub, str) or not _SUB.fullmatch(sub):
            return
        elif kind == "subscribe":
            self._subscribe(sub, message.get("token"))
            self.wake.set()
        elif kind == "unsubscribe":
            self.subs.pop(sub, None)
        elif kind == "resync" and (known := self.subs.get(sub)) is not None:
            known.needs_snapshot = True
            if self._may_resync(known):
                self.wake.set()

    def stop(self, code: int = CLOSE_TRY_AGAIN) -> None:
        """Acaba agora, mesmo com um envio parado: a conexão que saiu da conta não segura mais nada."""
        self._stopped = code
        self.wake.set()
        if self._sending is not None:
            self._sending.cancel()

    def _subscribe(self, sub: str, token: Any) -> None:
        # um id nunca volta, nem depois de fechado: nenhuma das duas abas pode receber a call da outra
        if self.subs.pop(sub, None) is not None or sub in self._used:
            self._notice(sub, type="detached", reason="session_ended")
            return
        if len(self._used) >= MAX_USED_IDS:
            self.stop()
            return
        session_id = session_hash(token) if is_session_token(token) else ""
        session = self._session(session_id)
        if session is None:  # o id não é gasto: sem sessão não há de quem descontar, e nada abriu
            self._notice(sub, type="detached", reason="session_ended")
            return
        user_id = int(session.user.id)
        if not self._user_ids.allow(str(user_id)):  # o id não é gasto: nunca abriu
            self._notice(sub, user_id, type="error", code="limit")
            return
        self._used.add(sub)
        own = [other for other in self.subs.values() if other.user_id == user_id]
        same = [other for other in own if other.session_id == session_id]
        if len(self.subs) >= MAX_SUBSCRIPTIONS or len(own) >= MAX_PER_USER or len(same) >= MAX_PER_SESSION:
            self._notice(sub, user_id, type="error", code="limit")
            return
        guild_id = session.place.guild_id if session.place is not None else None
        self.subs[sub] = Subscription(sub, session_id, user_id, guild_id)
        if session.place is not None and (activity := getattr(self.ctx, "activity", None)) is not None:
            activity.recheck_soon(session_id, session)  # a aba já abre; quem saiu da instância é tirado em seguida

    def _notice(self, sub: str, user_id: int | None = None, **message: Any) -> None:
        """Uma recusa por aba. Sem sessão válida ou com id repetido, usa uma fila à parte."""
        if user_id is None:
            # Ids repetidos e ids sem sessão em filas separadas: um não desaloja o outro.
            pending = self._reused if sub in self._used else self._detached
            limit = MAX_ANON_REFUSALS
        else:
            # ids que passaram do limitador (``_used``) têm a própria fila, do tamanho do limitador: as recusas do excesso não os desalojam
            key = (user_id, sub in self._used)
            if key not in self._notices and len(self._notices) >= MAX_SUBSCRIPTIONS:
                return
            pending = self._notices.setdefault(key, {})
            limit = MAX_IDS_PER_USER if key[1] else MAX_PER_USER
        pending.pop(sub, None)
        if len(pending) >= limit:
            del pending[next(iter(pending))]
        pending[sub] = {"to": [sub], **message}

    # ------------------------------------------------------------------ conferências

    def _session(self, session_id: str) -> Optional[Session]:
        """A sessão ainda vale? Não conta como uso: uma aba aberta não renova a sessão."""
        session = peek_session(self.ctx, session_id, self.fingerprint, PANEL_AND_ACTIVITY)
        bans = user_bans_of(self.ctx.pool)
        if session is None or (bans is not None and bans.is_blocked(session.user.id)):
            return None
        return session

    def _may_see(self, sub: Subscription) -> bool:
        """Conferido imediatamente antes de cada envio, sem ``await`` no meio."""
        return (
            self.subs.get(sub.sub) is sub
            and sub.call is not None
            and self._session(sub.session_id) is not None
            and not isinstance(look(sub.call, sub.user_id), str)
        )

    def _may_resync(self, sub: Subscription) -> bool:
        return self.ctx.clock() - sub.snapshot_at >= RESYNC_EVERY_S

    def _check_link(self) -> None:
        if self._stopped is not None:
            raise LinkClosed(self._stopped)
        if not self.ctx.keys.still_valid(self.fingerprint, self.ctx.wall_clock()):
            raise LinkClosed(CLOSE_SESSION)
        if not sessions_available(self.ctx.store, user_bans_of(self.ctx.pool)):
            raise LinkClosed(CLOSE_TRY_AGAIN)
        if self.ctx.clock() - self._heard_at >= SILENCE_S:
            raise LinkClosed(CLOSE_TRY_AGAIN)

    # ------------------------------------------------------------------ a rodada

    async def run(self) -> None:
        """Rodadas até a conexão acabar (``LinkClosed``)."""
        try:
            while True:
                self.wake.clear()
                await self.round()
                await self.pause(MIN_GAP_S)
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), TICK_S - MIN_GAP_S)
        finally:
            for read in self.reads.values():
                read.cancel()

    async def _deliver(self, text: str) -> None:
        """O único caminho até o painel. A chave, o desligamento e o silêncio são conferidos em cada envio: um painel lento pode levar
        minutos numa rodada."""
        self._check_link()
        self._sending = asyncio.current_task()
        try:
            await self._send(text)
        except asyncio.CancelledError:
            if self._stopped is None:
                raise
            raise LinkClosed(self._stopped) from None
        finally:
            self._sending = None

    async def round(self) -> None:
        self._check_link()
        await self._housekeeping()
        crowd = self._crowd()
        for sub in list(self.subs.values()):
            await self._place(sub, crowd)
        viewers: dict[Any, list[Subscription]] = {}
        for sub in self.subs.values():
            if sub.call is not None:
                viewers.setdefault(sub.call.player, []).append(sub)
        self.feeds = {player: self.feeds.get(player) or Feed(str(player.queue.epoch)) for player in viewers}
        for player, subs in viewers.items():
            feed, error = self.feeds[player], None
            try:
                error = await self._feed(feed, subs)
            except LinkClosed:
                raise
            except Exception as exc:  # noqa: BLE001 - um player com defeito não apaga a tela das outras calls
                error = exc
            if error is not None and not feed.failed:  # um aviso, não um por segundo
                logger.error("Estado ao vivo: falha ao montar o player", exc_info=error)
            feed.failed = error is not None

    async def _housekeeping(self) -> None:
        # O que chegar durante os envios fica para a próxima rodada: os players não esperam.
        notices = [self._reused, self._detached, *self._notices.values()]
        self._reused, self._detached, self._notices = {}, {}, {}
        for pending in notices:
            for notice in pending.values():
                await self._deliver(dumps(notice))
        if self._pong_due:
            self._pong_due = False
            await self._deliver('{"type":"pong"}')
        if self.ctx.clock() - self._pinged_at >= PING_EVERY_S:
            self._pinged_at = self.ctx.clock()
            await self._deliver('{"type":"ping"}')

    def _crowd(self) -> Counter[int]:
        """Em quantas calls com player cada pessoa aparece agora: quem está em uma só, a que já via, não precisa ser procurado de novo."""
        crowd: Counter[int] = Counter()
        if self.subs:
            for bot in self.ctx.pool.get_all_bots():
                for guild_id in list(bot.music.players):
                    if bot.gateway_up(guild_id) and (channel := bot_channel(bot, guild_id)) is not None:
                        crowd.update(channel.voice_states.keys())
        return crowd

    async def _place(self, sub: Subscription, crowd: Counter[int]) -> None:
        """Qual call a aba vê agora."""
        if self.subs.get(sub.sub) is not sub:
            return
        if self._session(sub.session_id) is None:
            del self.subs[sub.sub]
            await self._detach(sub, "session_ended")
            return
        before = sub.call
        if before is not None and crowd[sub.user_id] == 1 and not isinstance(look(before, sub.user_id), str):
            return
        offline = sub.told == "bot_offline"  # promete uma volta: vale só até os gateways poderem responder
        news = before is None and sub.told is not None and self._adding_changed(sub)
        if before is None and sub.told is not None and not offline and not news and not crowd[sub.user_id]:
            return
        found: Any = resolve_call(self.ctx.pool, sub.user_id, sub.guild_id)
        if not isinstance(found, str) and isinstance(refused := look(found, sub.user_id), str):
            found = refused  # o player está encerrando, ou a pessoa não está no cache de membros
        if isinstance(found, str):
            sub.call = None
            reason = detached_reason(found, before, sub.user_id)
            if (
                before is not None or sub.told is None or news or (offline and reason != sub.told)
            ):  # os outros motivos saem uma vez
                await self._detach(sub, reason)
            return
        if before is not None and found == before:
            return
        sub.call, sub.needs_snapshot, sub.snapshot_at = found, True, float("-inf")
        if before is not None:
            await self._detach(sub, "moved")

    async def _detach(self, sub: Subscription, reason: str) -> None:
        sub.told, sub.me = reason, ""
        sub.adding, sub.adding_at = None, self.ctx.clock()
        if reason != "session_ended":  # sem sessão não há pedido
            sub.adding = self._queueing(sub)
        await self._deliver(dumps({"to": [sub.sub], "type": "detached", "reason": reason, **(sub.adding or {})}))

    def _queueing(self, sub: Subscription) -> dict[str, Any]:
        surface = "panel" if sub.guild_id is None else "activity"
        return detached_fields(self.ctx, Actor(sub.user_id, surface, sub.guild_id))

    def _adding_changed(self, sub: Subscription) -> bool:
        """A pessoa entrou numa call sem player ou saiu dela, um bot ficou livre ou entrou no servidor."""
        if self.ctx.clock() - sub.adding_at < ADDING_EVERY_S:
            return False
        sub.adding_at = self.ctx.clock()
        return self._queueing(sub) != sub.adding

    def _refresh_guild_data(self, feed: Feed, call: Call) -> None:
        """Pede a configuração do servidor sem esperar por ela; enquanto não chega vale a última lida."""
        every = 0.0 if call.player.requests.items else GUILD_DATA_S
        if feed in self.reads or self.ctx.clock() - feed.guild_data_at < every:
            return
        feed.guild_data_at = self.ctx.clock()
        read = asyncio.get_running_loop().create_task(self._read_guild_data(feed, call))
        self.reads[feed] = read
        read.add_done_callback(lambda _: self.reads.pop(feed, None))

    def _roles_known(self, read_at: float) -> bool:
        return self.ctx.clock() - read_at <= ROLES_KNOWN_S

    async def _read_guild_data(self, feed: Feed, call: Call) -> None:
        started = self.ctx.clock()
        try:
            feed.guild_data = await read_guild_data(call.bot, call.guild_id)
            feed.guild_data_failed = False
            if call.player.requests.items and not self._roles_known(feed.guild_data_read_at):
                self.wake.set()  # os pedidos dos outros esperavam por esta leitura
            feed.guild_data_read_at = started
        except Exception as exc:  # noqa: BLE001 - vale a última lida; o serviço confere os cargos de novo em cada ação
            if not feed.guild_data_failed:
                logger.warning("Estado ao vivo: configuração do servidor não lida (%s)", type(exc).__name__)
            feed.guild_data_failed = True
        if not feed.guild_data_tried:
            feed.guild_data_tried = True
            self.wake.set()  # quem abriu a tela esperava por esta leitura

    async def _feed(self, feed: Feed, subs: list[Subscription]) -> Optional[Exception]:
        """Manda o que mudou no player. Devolve o erro de uma pessoa, se houve: ele não tira nada de quem vem depois dela."""
        call = subs[0].call
        assert call is not None
        self._refresh_guild_data(feed, call)
        if not feed.guild_data_tried:
            return None
        scene, read_at = read_scene(call, feed.guild_data), feed.guild_data_read_at
        if scene is None:
            return None  # o bot saiu ou o gateway caiu durante um envio: a próxima rodada avisa
        changed = feed.update(self.ctx.pool, scene, self._now_ms())
        ready = [sub for sub in subs if not sub.needs_snapshot] if changed else []
        to = [sub for sub in ready if self._may_see(sub)]
        for sub in set(ready) - set(to):
            sub.needs_snapshot = True  # perdeu este ``patch``
        if to:
            await self._deliver(frame(self._head(feed, "patch", *to), changed))
        error: Optional[Exception] = None
        for sub in subs:
            try:
                await self._person(feed, scene, read_at, sub)
            except LinkClosed:
                raise
            except Exception as exc:  # noqa: BLE001 - quem chama põe no log
                error = error or exc
        return error

    async def _person(self, feed: Feed, scene: Scene, read_at: float, sub: Subscription) -> None:
        """``read_at``: a leitura dos cargos que ``scene`` leva. Outra pode acabar durante os envios, e não vale para esta cena."""
        member = scene.guild.get_member(sub.user_id)
        if member is None or not self._may_see(sub):
            sub.needs_snapshot = True
            self.wake.set()  # saiu ou perdeu a sessão no meio da rodada: a próxima avisa, já
            return
        me = feed.person(scene, member, roles_known=self._roles_known(read_at))
        if sub.needs_snapshot and self._may_resync(sub):
            sub.needs_snapshot, sub.snapshot_at, sub.me = False, self.ctx.clock(), me
            await self._deliver(frame(self._head(feed, "snapshot", sub), {**feed.sections, "me": me}))
        elif me != sub.me and not sub.needs_snapshot:
            sub.me = me
            await self._deliver(f'{{"to":["{sub.sub}"],"type":"me",{me[1:]}')

    def _head(self, feed: Feed, kind: str, *subs: Subscription) -> dict[str, Any]:
        to = [sub.sub for sub in subs]
        return {"to": to, "type": kind, "epoch": feed.epoch, "seq": feed.seq, "server_ms": self._now_ms()}

    def _now_ms(self) -> int:
        return int(self.ctx.wall_clock() * 1000)
