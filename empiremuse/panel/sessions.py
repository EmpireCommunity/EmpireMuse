"""Sessões do painel e tentativas de login. Nunca guardam tokens do Discord.

A memória é a autoridade das leituras (lookups síncronos). Com persistência ligada (T-PZ-SESS, contrato v2), cada mudança vai
ao banco pelo gravador FIFO de ``panel/session_persistence.py`` e o banco é lido **uma vez** na subida; até essa carga terminar o
store não está ``ready`` e as rotas de sessão respondem 503. Revogações recebidas antes do ``ready`` (logout, ``DELETE /session``,
``revoke_user``) ficam num conjunto pré-``ready`` que filtra a carga (C5).

Um relógio só (C3): ``SessionStore.now()`` (epoch, em segundos) é a fonte do store, do apagamento e das datas da API. Os ids de
cookie e os tokens da API ficam na memória e no banco só pelo SHA-256.

As sessões da Activity (``ActivitySessionStore``) são outra coisa (``Session.kind``): só memória, limites próprios, e só valem na rota da API
que declara o tipo ``activity`` (``api/session_kinds.py``).
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Optional

from cachetools import TTLCache

from empiremuse.panel.settings import PanelSettings
from empiremuse.rules.panel_session_record import KIND_API, KIND_COOKIE, SessionRecord, select_for_load, session_hash
from empiremuse.rules.user_cleanup import SessionPurgeError, UserCleanupError

if TYPE_CHECKING:
    from empiremuse.panel.session_persistence import SessionPersistence, WriteOp

logger = logging.getLogger(__name__)
MAX_SESSIONS_PER_USER = 5
MAX_SESSIONS_TOTAL = 10_000
MAX_PRE_READY_REVOCATIONS = 10_000
# 36 bytes = 48 caracteres: o base64 do cookie assinado não leva "=" (que forçaria aspas no valor do cookie)
SESSION_ID_BYTES = 36
ATTEMPT_TTL_SECONDS = 10 * 60
MAX_PENDING_ATTEMPTS = 10_000
SWEEP_INTERVAL_SECONDS = 60
FUTURE_SKEW_SECONDS = 60  # C3: criada ou vista mais de 60 s "no futuro" = o relógio voltou: expirada
LAST_SEEN_FLUSH_SECONDS = 60
REVOCATION_FLUSH_TIMEOUT_S = 5.0
REVOKE_USER_TIMEOUT_S = 10.0
CLOSE_TIMEOUT_S = 5.0
MS = 1000
# 256 bits, opaco: o token da API do painel externo (``X-EM-Session``); o store só guarda o SHA-256 dele
API_TOKEN_BYTES = 32
SESSION_PANEL = "panel"  # login pelo navegador (painel genérico e API)
SESSION_ACTIVITY = "activity"  # a pessoa dentro da Activity, presa ao servidor e à instância
ACTIVITY_SESSIONS_PER_USER = 3
ACTIVITY_SESSIONS_TOTAL = 2_000
ACTIVITY_IDLE_SECONDS = 60 * 60
ACTIVITY_TTL_SECONDS = 4 * 60 * 60
ACTIVITY_OPENINGS = 10 * ACTIVITY_SESSIONS_TOTAL
ACTIVITY_OPENING_SECONDS = 24 * 60 * 60  # por quanto tempo uma sessão nova na mesma instância é só a renovação
ACTIVITY_UNCONFIRMED_SECONDS = 10 * 60  # com o Discord fora, a sessão da Activity vive isto desde a última conferência

Clock = Callable[[], float]


@dataclass(frozen=True)
class PanelUser:
    id: str
    username: str
    global_name: Optional[str]
    avatar: Optional[str]


@dataclass(frozen=True)
class ManagedGuild:
    id: str
    name: str
    icon: Optional[str]
    permissions: int
    owner: bool


@dataclass(frozen=True)
class ActivityPlace:
    """Onde a sessão da Activity nasceu. Nada disto é credencial."""

    guild_id: int
    instance_id: str = field(repr=False)


@dataclass
class Session:
    user: PanelUser
    guilds: tuple[ManagedGuild, ...]
    created_at: float
    last_seen: float
    consented_at: Optional[float] = None  # só quando o login saiu com ``prompt=consent`` (apagar dados exige isso)
    key_fingerprint: Optional[str] = None  # só nas sessões da API externa: a impressão da chave de serviço que a criou
    # T-660: só os ids dos servidores em que a pessoa é MEMBRO (não gerencia) e que têm bot pronto, lidos no login da API externa.
    # Pré-filtro da visão de membro, nunca decisão; fora de ``repr`` e de todo payload; o painel legado deixa vazio.
    member_guild_ids: frozenset[str] = field(default=frozenset(), repr=False)
    kind: str = SESSION_PANEL
    place: Optional[ActivityPlace] = None  # só nas da Activity
    confirmed_at: float = 0.0  # só nas da Activity: quando o Discord disse por último que a pessoa está na instância


def _ms(seconds: float) -> int:
    return int(seconds * MS)


def _record_of(id_hash: str, session: Session) -> SessionRecord:
    user = session.user
    return SessionRecord(
        id_hash=id_hash,
        kind=KIND_API if session.key_fingerprint is not None else KIND_COOKIE,
        key_fingerprint=session.key_fingerprint,
        user={"id": user.id, "username": user.username, "global_name": user.global_name, "avatar": user.avatar},
        guilds=tuple(
            {"id": g.id, "name": g.name, "icon": g.icon, "owner": g.owner, "permissions": str(g.permissions)}
            for g in session.guilds
        ),
        member_guild_ids=tuple(session.member_guild_ids),
        created_ms=_ms(session.created_at),
        last_seen_ms=_ms(session.last_seen),
        consented_ms=None if session.consented_at is None else _ms(session.consented_at),
    )


def _session_of(record: SessionRecord) -> Session:
    user = record.user
    return Session(
        PanelUser(str(user["id"]), str(user["username"]), user["global_name"], user["avatar"]),
        tuple(
            ManagedGuild(str(g["id"]), str(g["name"]), g["icon"], int(g["permissions"]), bool(g["owner"]))
            for g in record.guilds
        ),
        created_at=record.created_ms / MS,
        last_seen=record.last_seen_ms / MS,
        consented_at=None if record.consented_ms is None else record.consented_ms / MS,
        key_fingerprint=record.key_fingerprint,
        member_guild_ids=frozenset(record.member_guild_ids),
    )


class SessionStore:
    """Sessões com TTL absoluto, ociosidade e limites (5 por usuário, 10.000 no total).

    Ao exceder um limite remove a sessão mais antiga; a nova nunca é recusada.
    Expiradas são removidas no acesso e por uma varredura preguiçosa (no máximo 1 por minuto).
    """

    def __init__(self, settings: PanelSettings, clock: Clock = time.time) -> None:
        self._ttl = settings.session_ttl_hours * 3600
        self._idle = settings.session_idle_minutes * 60
        self._clock = clock
        self._sessions: OrderedDict[str, Session] = OrderedDict()  # chave: SHA-256 do id do cookie ou do token
        self._next_sweep = clock() + SWEEP_INTERVAL_SECONDS
        self._user_listeners: list[Callable[[str], None]] = []
        self._reset_listeners: list[Callable[[], None]] = []
        self._persistence: Optional[SessionPersistence] = None
        self._ready = True
        self._closing = False  # ``close`` começou: o gravador para, nenhuma rota de sessão atende (503)
        self._pre_ids: set[str] = set()
        self._pre_users: set[str] = set()
        self._pre_dropped = 0
        self._pre_all = False  # ``forget_all`` antes do ``ready``: a carga não restaura nada
        self._dirty: set[str] = set()  # last_seen mudou desde a última gravação
        self._is_blocked: Callable[[str], bool] = lambda _user_id: False
        self._seen_task: Optional[asyncio.Task[None]] = None
        self._index_task: Optional[asyncio.Task[None]] = None

    # ------------------------------------------------------------------ relógio, prontidão e persistência

    def now(self) -> float:
        """O relógio único (C3): store, apagamento e datas da API leem daqui."""
        return self._clock()

    @property
    def ready(self) -> bool:
        """Falso só com persistência ligada e a carga da subida ainda por terminar."""
        return self._ready

    @property
    def closing(self) -> bool:
        """Verdadeiro desde o início de ``close``: a revogação não chegaria mais ao banco, então toda rota de sessão dá 503."""
        return self._closing

    @property
    def persistent(self) -> bool:
        return self._persistence is not None

    def attach(self, persistence: SessionPersistence, *, is_blocked: Optional[Callable[[str], bool]] = None) -> None:
        """Liga a persistência (antes de qualquer pedido): o store fica não ``ready`` até ``start`` carregar o banco."""
        self._persistence = persistence
        self._ready = False
        if is_blocked is not None:
            self._is_blocked = is_blocked

    def detach(self) -> None:
        """Desliga a persistência antes da subida (volta ao modo só memória, ``ready``)."""
        self._persistence = None
        self._ready = True

    async def start(self, *, sleep: Callable[[float], Any] = asyncio.sleep) -> None:
        """Sobe o gravador, lê o banco uma vez, filtra (MAC, prazo, revogação pré-``ready``, banidos) e fica ``ready``."""
        persistence = self._persistence
        if persistence is None:
            self._ready = True
            return
        try:
            persistence.start()
            docs = (
                await persistence.read_all()
            )  # os índices vêm depois do ``ready``: banco fora custa um prazo, não dois
            # daqui até ``_ready = True`` não há ``await``: o que foi revogado durante a carga já está nos conjuntos
            restored = self._restore(persistence, docs or [])
            logger.info(
                "Sessões do painel: %d restaurada(s) (fonte %s)%s",
                restored,
                persistence.source,
                "" if docs is not None else "; carga falhou, todos começam deslogados",
            )
        except Exception as exc:  # noqa: BLE001 - fail closed: store vazio e ``ready`` (nunca 503 para sempre)
            logger.warning("Sessões do painel: subida da persistência falhou (%s); store vazio", type(exc).__name__)
        self._pre_all = False
        self._pre_ids.clear()
        self._pre_users.clear()
        self._ready = True
        if self._closing:  # o desligamento começou durante a carga: nada é agendado depois do ``close``
            return
        loop = asyncio.get_running_loop()
        self._seen_task = loop.create_task(self._seen_loop(sleep))
        self._index_task = loop.create_task(persistence.ensure_indexes())  # melhor esforço; falha só vai ao log

    def _restore(self, persistence: SessionPersistence, docs: list[Any]) -> int:
        if self._pre_all:  # ``hardreset`` durante a carga: a purga já está na fila, nada volta
            logger.info("Sessões do painel: carga descartada (hardreset durante a subida)")
            return 0
        result = select_for_load(
            docs,
            persistence.key,
            now_ms=_ms(self.now()),
            ttl_ms=_ms(self._ttl),
            idle_ms=_ms(self._idle),
            limit=MAX_SESSIONS_TOTAL,
            revoked_ids=self._pre_ids,
            revoked_users=self._pre_users,
        )
        counts = dict(result.counts)
        discard = list(result.discard_ids)
        restored = 0
        for record in result.kept:
            if self._is_blocked(record.user_id):
                counts["banned"] = counts.get("banned", 0) + 1
                discard.append(record.id_hash)
                continue
            self._admit(record.id_hash, _session_of(record), persist=False)
            restored += 1
        for doc_id in discard:
            persistence.delete(doc_id)
        if counts:
            logger.info(
                "Sessões do painel: descartadas na carga: %s",
                ", ".join(f"{reason}={count}" for reason, count in sorted(counts.items())),
            )
        return restored

    async def _seen_loop(self, sleep: Callable[[float], Any]) -> None:
        while True:
            await sleep(LAST_SEEN_FLUSH_SECONDS)
            try:
                self.flush_last_seen()
            except Exception as exc:  # noqa: BLE001 - o lote seguinte tenta de novo; só o tipo vai ao log
                logger.warning("Sessões do painel: lote de last_seen falhou (%s)", type(exc).__name__)

    def flush_last_seen(self) -> int:
        """O lote de ``last_seen`` (C1): só sessões ainda vivas, como ``replace`` sem upsert do documento inteiro."""
        persistence = self._persistence
        if persistence is None:
            self._dirty.clear()
            return 0
        now = self.now()
        self._sweep(now)
        sent = 0
        for id_hash in sorted(self._dirty):
            session = self._sessions.get(id_hash)
            if session is not None and not self._is_expired(session, now):
                persistence.save_seen(_record_of(id_hash, session), _ms(self._ttl), _ms(self._idle))
                sent += 1
        self._dirty.clear()
        return sent

    async def flush_revocations(self, op: Optional[WriteOp], timeout: float = REVOCATION_FLUSH_TIMEOUT_S) -> bool:
        """Espera o delete DESTE logout (``op``, o que ``destroy``/``destroy_api`` devolveram), com prazo; ``True`` sem
        persistência ou sem nada a apagar."""
        if op is None or self._persistence is None:
            return True
        return await self._persistence.writer.wait_done(op, timeout)

    async def close(self, timeout: float = CLOSE_TIMEOUT_S) -> int:
        """Desligamento limpo: último lote de ``last_seen`` e flush com prazo; devolve (e loga) a contagem pendente. Daqui em
        diante o store fica ``closing``: as rotas de sessão (inclusive logout e ``DELETE /session``) dão 503, porque uma
        revogação aceita agora não chegaria ao banco e a sessão voltaria no reinício."""
        self._closing = True
        for task in (self._seen_task, self._index_task):
            if task is not None:
                task.cancel()
        self._seen_task = self._index_task = None
        if self._persistence is None:
            return 0
        if self._ready:
            self.flush_last_seen()
        left = await self._persistence.close(timeout)
        if left:
            logger.warning("Sessões do painel: %d gravação(ões) pendente(s) no desligamento", left)
        return left

    # ------------------------------------------------------------------ criação e leitura

    def create(self, user: PanelUser, guilds: tuple[ManagedGuild, ...], *, consented: bool = False) -> str:
        session_id = secrets.token_urlsafe(SESSION_ID_BYTES)
        self._insert(_cookie_id(session_id), user, guilds, consented=consented)
        return session_id

    def create_api(
        self,
        user: PanelUser,
        guilds: tuple[ManagedGuild, ...],
        key_fingerprint: str,
        *,
        member_guild_ids: frozenset[str] = frozenset(),
    ) -> str:
        """Sessão da API externa: devolve o token (mostrado uma única vez); no store fica só o SHA-256 dele, preso à chave."""
        token = secrets.token_urlsafe(API_TOKEN_BYTES)
        self._insert(_api_id(token), user, guilds, key_fingerprint=key_fingerprint, member_guild_ids=member_guild_ids)
        return token

    def _insert(
        self,
        id_hash: str,
        user: PanelUser,
        guilds: tuple[ManagedGuild, ...],
        *,
        consented: bool = False,
        key_fingerprint: Optional[str] = None,
        member_guild_ids: frozenset[str] = frozenset(),
    ) -> None:
        now = self.now()
        self._sweep(now)
        session = Session(
            user,
            tuple(guilds),
            created_at=now,
            last_seen=now,
            consented_at=now if consented else None,
            key_fingerprint=key_fingerprint,
            member_guild_ids=frozenset(member_guild_ids),
        )
        self._admit(id_hash, session, persist=True)

    def _admit(self, id_hash: str, session: Session, *, persist: bool) -> None:
        """Entra na memória respeitando os limites (despejo do mais antigo, que também sai do banco)."""
        own = [sid for sid, s in self._sessions.items() if s.user.id == session.user.id]
        for sid in own[: max(0, len(own) - MAX_SESSIONS_PER_USER + 1)]:
            self._forget(sid)
        while len(self._sessions) >= MAX_SESSIONS_TOTAL:
            self._forget(next(iter(self._sessions)))
        self._sessions[id_hash] = session
        if persist and self._persistence is not None:
            self._persistence.save_new(_record_of(id_hash, session), _ms(self._ttl), _ms(self._idle))

    def get(self, session_id: Optional[str]) -> Optional[Session]:
        """Sessão do cookie do painel genérico (uma sessão da API nunca sai por aqui)."""
        return self._lookup(_cookie_id(session_id) if session_id else None, None)

    def get_api(self, token: Optional[str], key_fingerprint: str) -> Optional[Session]:
        """Sessão da API pelo token; só vale para a chave de serviço que a criou (outra impressão = ausente)."""
        return self._lookup(_api_id(token) if token else None, key_fingerprint)

    def peek_api(self, id_hash: str, key_fingerprint: str) -> Optional[Session]:
        """A sessão da API pelo hash do token, sem contar como uso: um socket aberto a confere e não renova a ociosidade."""
        session = self._sessions.get(id_hash)
        if session is None or session.key_fingerprint != key_fingerprint or self._is_expired(session, self.now()):
            return None
        return session

    def _lookup(self, id_hash: Optional[str], key_fingerprint: Optional[str]) -> Optional[Session]:
        if not id_hash:
            return None
        session = self._sessions.get(id_hash)
        if session is None or session.key_fingerprint != key_fingerprint:
            return None
        now = self.now()
        if self._is_expired(session, now):
            self._forget(id_hash)
            return None
        session.last_seen = now
        self._dirty.add(id_hash)
        return session

    def expires_at(self, session: Session) -> float:
        """O fim absoluto da sessão (TTL), no relógio do store; a ociosidade pode encerrá-la antes."""
        return session.created_at + self._ttl

    # ------------------------------------------------------------------ revogação

    def _forget(self, id_hash: str) -> Optional[WriteOp]:
        """Sai da memória na hora e o ``delete_one`` vai para a fila (antes do ``ready``: também para o conjunto pré-``ready``).
        Devolve a operação do delete (``None`` sem persistência)."""
        self._sessions.pop(id_hash, None)
        self._dirty.discard(id_hash)
        if not self._ready:
            self._remember(self._pre_ids, id_hash)
        if self._persistence is not None:
            return self._persistence.delete(id_hash)
        return None

    def _remember(self, bucket: set[str], value: str) -> None:
        if value in bucket or len(self._pre_ids) + len(self._pre_users) < MAX_PRE_READY_REVOCATIONS:
            bucket.add(value)
            return
        self._pre_dropped += 1
        logger.warning("Sessões do painel: %d revogação(ões) pré-ready além do teto", self._pre_dropped)

    def destroy(self, session_id: Optional[str]) -> Optional[WriteOp]:
        """Logout do painel genérico; devolve o delete para ``flush_revocations``."""
        return self._forget(_cookie_id(session_id)) if session_id else None

    def destroy_api(self, token: Optional[str]) -> Optional[WriteOp]:
        """Logout da API; devolve o delete para ``flush_revocations``."""
        return self._forget(_api_id(token)) if token else None

    def _drop_user(self, user_id: str) -> int:
        mine = [sid for sid, session in self._sessions.items() if session.user.id == user_id]
        for sid in mine:
            self._sessions.pop(sid, None)
            self._dirty.discard(sid)
        if not self._ready:
            self._remember(self._pre_users, user_id)
        return len(mine)

    def _run_listeners(self, user_id: str) -> int:
        failures = 0
        for listener in self._user_listeners:  # quem guarda dados do usuário fora das sessões os descarta (sempre)
            try:
                listener(user_id)
            except Exception as exc:  # noqa: BLE001 - os outros ouvintes e as sessões seguem; só o tipo vai ao log
                logger.warning("Sessões: falha ao limpar dados do usuário (%s)", type(exc).__name__)
                failures += 1
        return failures

    def destroy_user(self, user_id: str) -> int:
        """Destrói todas as sessões do usuário (e só as dele) e enfileira o delete por ``user.id``; devolve quantas havia na
        memória. Levanta ``UserCleanupError`` (depois de tudo feito) se um ouvinte falhou. Apagamento e ban usam ``revoke_user``."""
        uid = str(user_id)
        destroyed = self._drop_user(uid)
        if self._persistence is not None:
            self._persistence.delete_users([uid])
        failures = self._run_listeners(uid)
        if failures:
            raise UserCleanupError(destroyed, failures)
        return destroyed

    async def revoke_user(self, user_id: str | int) -> int:
        """Apagamento e ban (C2): tira da memória **e** apaga por ``user.id`` no banco, aguardando a primeira tentativa (pega
        também o que só existe no banco). Levanta ``SessionPurgeError`` se o delete no banco falhou e ``UserCleanupError`` se
        só um ouvinte falhou, sempre depois de tudo feito."""
        uid = str(user_id)
        destroyed = self._drop_user(uid)
        ops = self._persistence.delete_users([uid]) if self._persistence is not None else []
        failures = self._run_listeners(uid)
        if ops and self._closing:  # o gravador parou: o delete não chega ao banco (apagamento PARTIAL, aviso do ban)
            logger.warning("Sessões do painel: revogação no desligamento não gravada no banco")
            raise SessionPurgeError(destroyed, failures + 1)
        if ops:
            from empiremuse.panel.session_persistence import wait_attempt

            loop = asyncio.get_running_loop()
            deadline = loop.time() + REVOKE_USER_TIMEOUT_S
            waiting = ops[0]
            while True:  # um login a cada espera: repurga e espera de novo, tudo no mesmo prazo de 10 s
                purged = not self._closing and await wait_attempt(waiting, max(0.0, deadline - loop.time()))
                late_ops, late = self._repurge(uid)
                if late:
                    destroyed += late
                    failures += self._run_listeners(uid)  # os dados do login tardio também saem
                if not purged or not late_ops:
                    break  # sem login novo, daqui ao retorno não há ``await``: nenhuma sessão do usuário sobra
                waiting = late_ops[0]
            if not purged:
                logger.warning("Sessões do painel: sessões guardadas de um usuário não apagadas do banco")
                raise SessionPurgeError(destroyed, failures + 1)
        if failures:
            raise UserCleanupError(destroyed, failures)
        return destroyed

    def _repurge(self, user_id: str) -> tuple[list[WriteOp], int]:
        """Depois da espera do ``revoke_user``: um login do mesmo usuário nesse meio tempo não sobrevive ao apagamento ou ao ban
        (sai da memória e o delete por ``user.id`` volta à fila, cancelando o insert pendente dele). Devolve as operações desse
        delete (o ``revoke_user`` espera por elas) e quantas sessões saíram."""
        late = self._drop_user(user_id)
        if late and self._persistence is not None:
            return self._persistence.delete_users([user_id]), late
        return [], late

    def forget_all(self) -> None:
        """``hardreset``: todos saem da memória e a coleção (ou o arquivo local) é apagada pela fila do gravador, depois do que
        já estava nela; as gravações pendentes são canceladas. Ouvintes não rodam: o ``hardreset`` apaga os dados em lote. No
        desligamento o gravador parou: a purga não entra na fila e o log avisa (o ``hardreset`` já derruba a coleção do Mongo)."""
        forgotten = len(self._sessions)
        self._sessions.clear()
        self._dirty.clear()
        for listener in self._reset_listeners:  # caches de usuário fora das sessões (respostas da ``Idempotency-Key``)
            try:
                listener()
            except Exception as exc:  # noqa: BLE001 - os outros ouvintes e a purga seguem; só o tipo vai ao log
                logger.warning("Sessões: falha ao limpar dados no hardreset (%s)", type(exc).__name__)
        if not self._ready:
            self._pre_all = True
        if self._persistence is None:
            return
        if self._closing:
            logger.warning(
                "Sessões do painel: hardreset no desligamento; %d sessão(ões) fora da memória, purga do banco não gravada",
                forgotten,
            )
            return
        self._persistence.purge()

    def purge_banned(self, user_ids: Iterable[int | str]) -> int:
        """A lista de banidos carregou: tira da memória e apaga do banco as sessões deles (T5). Devolve quantas havia na memória."""
        ids = sorted({str(user_id) for user_id in user_ids})
        targets = set(ids)
        doomed = [sid for sid, session in self._sessions.items() if session.user.id in targets]
        for sid in doomed:
            self._sessions.pop(sid, None)
            self._dirty.discard(sid)
        if not self._ready:  # a lista carregou durante a carga das sessões: o filtro da carga também os descarta
            for uid in ids:
                self._remember(self._pre_users, uid)
        if ids and self._persistence is not None:
            self._persistence.delete_users(ids)
        return len(doomed)

    def add_reset_listener(self, listener: Callable[[], None]) -> None:
        """Chamado no ``forget_all`` (``hardreset``), sem argumento: descarta o que guarda de todos os usuários."""
        if listener not in self._reset_listeners:
            self._reset_listeners.append(listener)

    def add_user_listener(self, listener: Callable[[str], None]) -> None:
        """Registra o que roda em ``destroy_user``/``revoke_user`` (apagamento de dados, banimento)."""
        if listener not in self._user_listeners:
            self._user_listeners.append(listener)

    def _is_expired(self, session: Session, now: float) -> bool:
        return _expired(session, now, self._ttl, self._idle)

    def _sweep(self, now: float) -> None:
        if now < self._next_sweep - SWEEP_INTERVAL_SECONDS:  # o relógio voltou: a varredura não fica adiada pelo salto
            self._next_sweep = now
        if now < self._next_sweep:
            return
        self._next_sweep = now + SWEEP_INTERVAL_SECONDS
        for sid in [sid for sid, s in self._sessions.items() if self._is_expired(s, now)]:
            self._forget(sid)


def _expired(session: Session, now: float, ttl: float, idle: float) -> bool:
    if max(session.created_at, session.last_seen) > now + FUTURE_SKEW_SECONDS:
        return True  # C3: o relógio voltou
    return now - session.created_at >= ttl or now - session.last_seen > idle


class ActivitySessionStore:
    """Sessões da Activity (PT-01): só na memória, nunca gravadas, 3 por pessoa e 2.000 no total, então nunca tiram uma sessão do painel.
    Sem conferência da instância há mais de 10 min (``api/activity_instances.py``) a sessão acaba, com o Discord fora ou não.
    Mesmo relógio e mesmos ouvintes de apagamento, banimento e ``hardreset`` do ``SessionStore`` (ligados em ``api/runtime.py``)."""

    def __init__(self, clock: Clock = time.time) -> None:
        self._clock = clock
        self._sessions: OrderedDict[str, Session] = OrderedDict()  # chave: SHA-256 do token
        # shortcut: acima do teto sai a abertura há mais tempo sem renovar, e a próxima renovação dela traria o bot; guardar no banco se um dia chegar perto
        self._openings: TTLCache[tuple[str, str], bool] = TTLCache(
            ACTIVITY_OPENINGS, ACTIVITY_OPENING_SECONDS, timer=clock
        )

    def first_opening(self, user_id: str, instance_id: str) -> bool:
        """A pessoa abriu a Activity agora, ou a tela dela só renovou a sessão na mesma instância? Cada chamada conta como abertura."""
        key = (user_id, instance_id)
        first = key not in self._openings
        self._openings[key] = True
        return first

    def left_instance(self, user_id: str, instance_id: str) -> None:
        """O Discord disse que a pessoa saiu: se voltar à mesma instância, é uma nova abertura."""
        self._openings.pop((user_id, instance_id), None)

    def create(self, user: PanelUser, place: ActivityPlace, key_fingerprint: str) -> str:
        """Devolve o token (mostrado uma única vez). Acima de um limite sai a sessão mais antiga."""
        now = self._clock()
        self._prune(now)
        own = [sid for sid, session in self._sessions.items() if session.user.id == user.id]
        for sid in own[: max(0, len(own) - ACTIVITY_SESSIONS_PER_USER + 1)]:
            del self._sessions[sid]
        while len(self._sessions) >= ACTIVITY_SESSIONS_TOTAL:
            self._sessions.popitem(last=False)
        token = secrets.token_urlsafe(API_TOKEN_BYTES)
        self._sessions[_api_id(token)] = Session(
            user,
            (),
            created_at=now,
            last_seen=now,
            key_fingerprint=key_fingerprint,
            kind=SESSION_ACTIVITY,
            place=place,
            confirmed_at=now,
        )
        return token

    def get_api(self, token: Optional[str], key_fingerprint: str) -> Optional[Session]:
        """A sessão pelo token (conta como uso); só vale para a chave de serviço que a criou."""
        session = self.peek_api(_api_id(token), key_fingerprint) if token else None
        if session is not None:
            session.last_seen = self._clock()
        return session

    def peek_api(self, id_hash: str, key_fingerprint: str) -> Optional[Session]:
        """A sessão pelo hash do token, sem contar como uso."""
        session = self._sessions.get(id_hash)
        if session is None or session.key_fingerprint != key_fingerprint:
            return None
        if self._is_expired(session, self._clock()):
            del self._sessions[id_hash]
            return None
        return session

    def expires_at(self, session: Session) -> float:
        return session.created_at + ACTIVITY_TTL_SECONDS

    def destroy_api(self, token: Optional[str]) -> None:
        if token:
            self._sessions.pop(_api_id(token), None)

    def sessions(self) -> list[tuple[str, Session]]:
        """As sessões ativas, cada uma com o hash do token."""
        self._prune(self._clock())
        return list(self._sessions.items())

    def _prune(self, now: float) -> None:
        for sid in [sid for sid, session in self._sessions.items() if self._is_expired(session, now)]:
            del self._sessions[sid]

    def discard(self, id_hash: str) -> None:
        self._sessions.pop(id_hash, None)

    def confirm(self, id_hash: str, session: Session) -> None:
        """O Discord disse agora que a pessoa está na instância. Não conta como uso."""
        now = self._clock()
        if self._active(id_hash, session, now):
            session.confirmed_at = now

    def active(self, id_hash: str, session: Session) -> bool:
        return self._active(id_hash, session, self._clock())

    def _active(self, id_hash: str, session: Session, now: float) -> bool:
        if self._sessions.get(id_hash) is not session:
            return False
        if self._is_expired(session, now):
            self.discard(id_hash)
            return False
        return True

    def unconfirmed_for(self, session: Session) -> float:
        """Há quantos segundos foi a última conferência."""
        return self._clock() - session.confirmed_at

    def destroy_user(self, user_id: str) -> None:
        """Apagamento de dados e banimento: saem as sessões da pessoa, e só as dela."""
        uid = str(user_id)
        for sid in [sid for sid, session in self._sessions.items() if session.user.id == uid]:
            del self._sessions[sid]
        for key in [key for key in self._openings if key[0] == uid]:
            self._openings.pop(key, None)

    def forget_all(self) -> None:
        self._sessions.clear()
        self._openings.clear()

    @staticmethod
    def _is_expired(session: Session, now: float) -> bool:
        unconfirmed = now - session.confirmed_at > ACTIVITY_UNCONFIRMED_SECONDS
        return unconfirmed or _expired(session, now, ACTIVITY_TTL_SECONDS, ACTIVITY_IDLE_SECONDS)


def sessions_available(store: Any, bans: Any) -> bool:
    """As rotas de sessão atendem? Não antes do ``ready``, nem no desligamento, nem com a lista de banidos fora (503, nunca 401)."""
    if not getattr(store, "ready", True) or getattr(store, "closing", False):
        return False
    return bans is None or bool(getattr(bans, "loaded", True))


def _api_id(token: str) -> str:
    return session_hash(token)


def _cookie_id(session_id: str) -> str:
    return session_hash(session_id)


@dataclass(frozen=True)
class LoginAttempt:
    state: str
    code_verifier: str
    next_path: str
    expires_at: float
    consent: bool = False  # o login saiu com ``prompt=consent``: decidido no início, nunca relido do callback


class LoginAttemptStore:
    """Tentativas de login pendentes: uso único e validade de 10 minutos."""

    def __init__(self, clock: Clock = time.monotonic) -> None:
        self._clock = clock
        self._attempts: OrderedDict[str, LoginAttempt] = OrderedDict()

    def create(self, state: str, code_verifier: str, next_path: str, consent: bool = False) -> str:
        now = self._clock()
        while self._attempts and (
            len(self._attempts) >= MAX_PENDING_ATTEMPTS or next(iter(self._attempts.values())).expires_at <= now
        ):
            self._attempts.popitem(last=False)
        attempt_id = secrets.token_urlsafe(SESSION_ID_BYTES)
        self._attempts[attempt_id] = LoginAttempt(state, code_verifier, next_path, now + ATTEMPT_TTL_SECONDS, consent)
        return attempt_id

    def consume(self, attempt_id: Optional[str]) -> Optional[LoginAttempt]:
        """Remove e devolve a tentativa (None se inexistente, já usada ou expirada)."""
        if not attempt_id:
            return None
        attempt = self._attempts.pop(attempt_id, None)
        if attempt is None or attempt.expires_at <= self._clock():
            return None
        return attempt
