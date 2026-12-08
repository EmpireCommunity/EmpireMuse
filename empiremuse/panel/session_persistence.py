"""Persistência das sessões do painel (T-PZ-SESS, contrato v2 §1 a §3): adaptadores (Mongo e arquivo local), gravador FIFO e ligação.

A memória do ``SessionStore`` é a autoridade das leituras; o banco é lido **uma vez**, na subida, e recebe cada mudança por um
**gravador único em FIFO** (C1): criação = ``insert``; ``last_seen`` = ``replace`` **sem upsert** do documento inteiro; revogação =
``delete_one`` ou ``delete_many`` por ``user.id``. Um delete enfileirado descarta as gravações pendentes do mesmo ``_id`` (ou do usuário),
e a falha de uma operação é tentada de novo com espera crescente **sem** furar a fila.

O adaptador nunca usa ``get_data``/``update_data``/``save_data`` (cache, upsert e modelo padrão). O Mongo usa a coleção crua
``global.panel_sessions`` (acessor ``MongoDatabase.panel_sessions_collection``); o self-host sem Mongo usa um arquivo próprio, nunca o
TinyMongo (o ``global.json`` dele guarda também ``global.users`` e o ``delete_matching`` local não apaga nada).

Logs: só contagens e o nome da fonte do segredo; erro do driver só como ``type(exc).__name__``; nunca ``_id``, hash ou id de usuário.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import stat
import threading
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Optional, Protocol

from empiremuse.rules.signing import derive_key
from empiremuse.rules.panel_session_record import (
    EXPIRES_FIELD,
    MAC_FIELD,
    SIGNED_FIELDS,
    RecordError,
    SessionRecord,
    expires_ms,
    seal,
)

logger = logging.getLogger(__name__)

LOAD_LIMIT = 10_000
LOCAL_DIR = "panel_sessions"  # subpasta própria (0700) do RUNTIME_DIR; o RUNTIME_DIR do self-host não muda de modo
LOCAL_FILE = "panel_sessions.json"
DIR_MODE = 0o700
FILE_MODE = 0o600
KEY_PURPOSE = "panel_sessions/v1/e{epoch}"
MAX_WRITE_ATTEMPTS = 5  # criação e last_seen; os deletes tentam até conseguir
BACKOFF_FIRST_S = 1.0
BACKOFF_MAX_S = 60.0
STUCK_WARNING_EVERY = (
    10  # banco recusando há N tentativas seguidas (cerca de 4 min com o backoff 1, 2, 4 ... 60 s): aviso de novo
)
LOAD_TIMEOUT_FLOOR_S = 1.0
MAX_TIME_SHARE = 0.8  # o ``maxTimeMS`` da carga fica abaixo do ``MONGO_TIMEOUT``
DEFAULT_MONGO_TIMEOUT_S = 30
PURGE_ATTEMPTS = 5
USERS_PER_DELETE = 1000  # ``$in`` por lote ao apagar banidos
MS = 1000

Sleep = Callable[[float], Awaitable[Any]]
WaitFor = Callable[
    [Awaitable[Any], float], Awaitable[Any]
]  # ``asyncio.wait_for``; os testes trocam pelo vencimento simulado


# As garantias do arquivo local (dono = euid, ``O_NOFOLLOW``, modos POSIX) não existem no Windows nativo: lá não há persistência
# local (só memória, com aviso); o Mongo funciona em qualquer sistema.
LOCAL_FILE_SUPPORTED = hasattr(os, "geteuid") and hasattr(os, "O_NOFOLLOW")


class UnsafeSessionFile(OSError):
    """O arquivo ou a pasta local não é do dono do processo, não é regular ou é um link: a persistência local fica recusada."""


class SessionBackend(Protocol):
    async def ensure_indexes(self) -> None: ...
    async def insert(self, doc: dict[str, Any]) -> None: ...
    async def replace(self, doc: dict[str, Any]) -> None: ...
    async def delete_one(self, doc_id: str) -> None: ...
    async def delete_users(self, user_ids: Sequence[str]) -> None: ...
    async def load(self, limit: int) -> list[Any]: ...
    async def purge(self) -> None: ...


# ================================================================================================== Mongo


class MongoSessionBackend:
    """A coleção crua do Mongo: ``insert_one``, ``replace_one`` sem upsert e deletes; nenhuma leitura fora da carga."""

    def __init__(self, collection: Any, *, timeout_s: float) -> None:
        self._collection = collection
        self._timeout_s = max(LOAD_TIMEOUT_FLOOR_S, float(timeout_s))

    async def ensure_indexes(self) -> None:
        await self._collection.create_index("user.id")
        await self._collection.create_index(EXPIRES_FIELD, expireAfterSeconds=0)
        await self._collection.create_index([("last_seen_ms", -1)])  # a carga ordena por ele (sem sort em memória)

    async def insert(self, doc: dict[str, Any]) -> None:
        await self._collection.insert_one(doc)

    async def replace(self, doc: dict[str, Any]) -> None:
        await self._collection.replace_one({"_id": doc["_id"]}, doc, upsert=False)

    async def delete_one(self, doc_id: str) -> None:
        await self._collection.delete_one({"_id": doc_id})

    async def delete_users(self, user_ids: Sequence[str]) -> None:
        await self._collection.delete_many({"user.id": {"$in": list(user_ids)}})

    async def load(self, limit: int) -> list[Any]:
        """Ordenada por ``last_seen_ms`` desc, com teto, projeção e ``maxTimeMS`` abaixo do ``MONGO_TIMEOUT``."""
        projection = {name: True for name in (*SIGNED_FIELDS, MAC_FIELD)}
        max_ms = int(self._timeout_s * MS * MAX_TIME_SHARE)
        cursor = self._collection.find({}, projection).sort("last_seen_ms", -1).limit(limit).max_time_ms(max_ms)
        return [_plain_ints(doc) for doc in await cursor.to_list(None)]

    async def purge(self) -> None:
        await self._collection.drop()


def _plain_ints(doc: Any) -> Any:
    """O PyMongo devolve inteiros de 64 bits (os ``*_ms``, acima de 2³¹) como ``bson.int64.Int64``, que a regra estrita
    (``type(x) is int``) recusaria: só esses viram ``int``, e só no nível de cima (onde ficam os ``*_ms``). ``bool`` e ``float``
    seguem como vieram; o MAC não muda (o JSON canônico de ``Int64`` e de ``int`` é o mesmo)."""
    if not isinstance(doc, dict):
        return doc
    from bson.int64 import Int64  # tardio: o arquivo local não depende do driver

    return {name: int(value) if isinstance(value, Int64) else value for name, value in doc.items()}


# ================================================================================================== arquivo local


def _check_owned(info: os.stat_result, *, directory: bool) -> None:
    kind_ok = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not kind_ok or info.st_uid != os.geteuid():
        raise UnsafeSessionFile("caminho local das sessões recusado")


def _user_id_of(doc: Mapping[str, Any]) -> Any:
    user = doc.get("user")
    return user.get("id") if isinstance(user, dict) else None


def _str_or_none(value: Any) -> Optional[str]:
    return value if isinstance(value, str) else None


def _last_seen_of(doc: Mapping[str, Any]) -> int:
    value = doc.get("last_seen_ms")
    return value if type(value) is int else 0


Docs = dict[str, dict[str, Any]]


class FileSessionBackend:
    """Um arquivo JSON próprio (lista de documentos), regravado inteiro e de forma atômica a cada operação.

    Pasta 0700 do euid (``lstat``: link recusado); o arquivo é aberto com ``O_NOFOLLOW``, tem de ser regular e do euid, e o modo
    0600 é reforçado por ``fchmod`` no descritor. A gravação vai para um temporário 0600 (``O_EXCL``), ``fsync`` e ``rename``.
    Sem TTL aqui: a carga apaga o que passou do teto; o vencido e o inválido saem pelos deletes da carga.

    Cada operação roda numa thread (``asyncio.to_thread``), e a carga corre fora do gravador FIFO; o ``wait_for`` da carga não
    para a thread dela. Por isso toda leitura-alteração-gravação (e a purga) passa por uma trava única, e o cache é lido DENTRO
    dela: nenhuma thread grava ou guarda um retrato mais velho que a última gravação.
    """

    def __init__(self, directory: Path) -> None:
        self._dir = Path(directory)
        self._path = self._dir / LOCAL_FILE
        self._docs: Optional[Docs] = None
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    # ---------------------------------------------------------------- disco (síncrono, numa thread)

    def _ensure_dir(self) -> None:
        try:
            os.mkdir(self._dir, DIR_MODE)
        except FileExistsError:
            pass
        info = os.lstat(self._dir)
        _check_owned(info, directory=True)
        if stat.S_IMODE(info.st_mode) != DIR_MODE:
            os.chmod(self._dir, DIR_MODE, follow_symlinks=False)

    def _read(self) -> Docs:
        self._ensure_dir()
        try:
            fd = os.open(self._path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return {}
        except OSError as exc:  # ELOOP: é um link
            raise UnsafeSessionFile("arquivo local das sessões recusado") from exc
        with os.fdopen(fd, "rb") as handle:
            _check_owned(os.fstat(handle.fileno()), directory=False)
            os.fchmod(handle.fileno(), FILE_MODE)
            raw = handle.read()
        try:
            data = json.loads(raw) if raw else []
        except ValueError:
            data = []  # ilegível: começa vazio (fail closed); a próxima gravação substitui
        docs = data if isinstance(data, list) else []
        return {doc["_id"]: doc for doc in docs if isinstance(doc, dict) and isinstance(doc.get("_id"), str)}

    def _write(self, docs: Docs) -> None:
        self._ensure_dir()
        body = json.dumps(list(docs.values()), separators=(",", ":"), ensure_ascii=True).encode("ascii")
        tmp = self._dir / f".{LOCAL_FILE}.{secrets.token_hex(8)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, FILE_MODE)
        try:
            os.fchmod(fd, FILE_MODE)
            view = memoryview(body)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.rename(tmp, self._path)  # troca o nome (um link no destino é substituído, nunca seguido)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        dir_fd = os.open(self._dir, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def _mutate(self, change: Callable[[Docs], bool]) -> None:
        with self._lock:
            docs = dict(self._docs) if self._docs is not None else self._read()
            if change(docs):
                self._write(docs)
            self._docs = docs

    async def _run(self, change: Callable[[Docs], bool]) -> None:
        await asyncio.to_thread(self._mutate, change)

    # ---------------------------------------------------------------- operações

    async def ensure_indexes(self) -> None:
        return None

    async def insert(self, doc: dict[str, Any]) -> None:
        stored = {name: value for name, value in doc.items() if name != EXPIRES_FIELD}

        def change(docs: Docs) -> bool:
            if stored["_id"] in docs:
                return False
            docs[stored["_id"]] = stored
            return True

        await self._run(change)

    async def replace(self, doc: dict[str, Any]) -> None:
        stored = {name: value for name, value in doc.items() if name != EXPIRES_FIELD}

        def change(docs: Docs) -> bool:
            if stored["_id"] not in docs:  # sem upsert: o apagado não volta
                return False
            docs[stored["_id"]] = stored
            return True

        await self._run(change)

    async def delete_one(self, doc_id: str) -> None:
        await self._run(lambda docs: docs.pop(doc_id, None) is not None)

    async def delete_users(self, user_ids: Sequence[str]) -> None:
        targets = set(user_ids)

        def change(docs: Docs) -> bool:
            # id malformado (lista, dict) num arquivo corrompido não pode levantar ``TypeError`` e travar a fila de revogações
            doomed = [doc_id for doc_id, doc in docs.items() if _str_or_none(_user_id_of(doc)) in targets]
            for doc_id in doomed:
                del docs[doc_id]
            return bool(doomed)

        await self._run(change)

    async def load(self, limit: int) -> list[Any]:
        """Os ``limit`` mais recentes por ``last_seen_ms``; o que passa do teto sai do arquivo já aqui (sem TTL, cresceria)."""
        kept: list[Any] = []

        def change(docs: Docs) -> bool:
            ordered = sorted(docs.values(), key=_last_seen_of, reverse=True)
            kept.extend(ordered[:limit])
            for doc in ordered[limit:]:
                del docs[doc["_id"]]
            return len(ordered) > limit

        await self._run(change)
        return kept

    async def purge(self) -> None:
        def remove() -> None:
            with self._lock:
                self._docs = {}
                self._path.unlink(missing_ok=True)

        await asyncio.to_thread(remove)


# ================================================================================================== gravador FIFO

OP_INSERT, OP_REPLACE, OP_DELETE, OP_DELETE_USERS = "insert", "replace", "delete", "delete_users"
OP_PURGE = "purge"  # ``hardreset``: apaga a coleção ou o arquivo inteiro, na ordem da fila


@dataclass(eq=False)
class WriteOp:
    kind: str
    doc_id: Optional[str] = None
    user_ids: tuple[str, ...] = ()
    doc: Optional[dict[str, Any]] = None
    cancelled: bool = False
    first_ok: Optional[bool] = None  # o resultado da primeira tentativa (``revoke_user`` espera por ele)
    attempted: asyncio.Event = field(default_factory=asyncio.Event)
    done: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def is_delete(self) -> bool:
        return self.kind in (OP_DELETE, OP_DELETE_USERS, OP_PURGE)

    def mark_attempt(self, ok: bool) -> None:
        if self.first_ok is None:
            self.first_ok = ok
            self.attempted.set()

    def finish(self) -> None:
        self.mark_attempt(not self.cancelled)
        self.done.set()


class SessionWriter:
    """Uma tarefa sequencial: a ordem da fila é a ordem no banco. Gravações pendentes do mesmo ``_id`` se fundem (a mais nova
    vale), então a fila tem no máximo uma gravação por sessão mais os deletes."""

    def __init__(
        self,
        backend: SessionBackend,
        *,
        sleep: Sleep = asyncio.sleep,
        index_timeout_s: float = LOAD_TIMEOUT_FLOOR_S,
        wait_for: WaitFor = asyncio.wait_for,
    ) -> None:
        self._backend = backend
        self._sleep = sleep
        self._wait_for = wait_for
        self._index_timeout_s = index_timeout_s  # índices depois da purga: banco travado não segura a fila (revogações)
        self._queue: deque[WriteOp] = deque()
        self._writes: dict[str, WriteOp] = {}  # gravação ainda não iniciada, por ``_id``
        self._deletes: dict[str, WriteOp] = {}  # delete_one ainda não iniciado, por ``_id``
        self._wake = asyncio.Event()
        self._task: Optional[asyncio.Task[None]] = None

    @property
    def pending(self) -> int:
        return sum(1 for op in self._queue if not op.cancelled and not op.done.is_set())

    @property
    def pending_deletes(self) -> int:
        return sum(1 for op in self._queue if op.is_delete and not op.cancelled and not op.done.is_set())

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run())

    # ---------------------------------------------------------------- enfileirar (síncrono, sem await)

    def _push(self, op: WriteOp) -> WriteOp:
        self._queue.append(op)
        self._wake.set()
        return op

    def write(self, kind: str, doc: dict[str, Any]) -> WriteOp:
        doc_id = doc["_id"]
        pending = self._writes.get(doc_id)
        if pending is not None:  # funde: a posição na fila fica, o conteúdo é o mais novo
            pending.doc = doc
            return pending
        op = WriteOp(kind, doc_id=doc_id, user_ids=(str(_user_id_of(doc)),), doc=doc)
        self._writes[doc_id] = op
        return self._push(op)

    def delete(self, doc_id: str) -> WriteOp:
        stale = self._writes.pop(doc_id, None)
        if stale is not None:
            stale.cancelled = True
        pending = self._deletes.get(doc_id)
        if pending is not None:
            return pending
        op = WriteOp(OP_DELETE, doc_id=doc_id)
        self._deletes[doc_id] = op
        return self._push(op)

    def delete_users(self, user_ids: Sequence[str]) -> WriteOp:
        targets = frozenset(str(user_id) for user_id in user_ids)
        for doc_id, op in list(self._writes.items()):
            if targets.intersection(op.user_ids):
                op.cancelled = True
                del self._writes[doc_id]
        return self._push(WriteOp(OP_DELETE_USERS, user_ids=tuple(sorted(targets))))

    def purge(self) -> WriteOp:
        """Tudo sai: as gravações ainda não iniciadas são canceladas e a purga entra na fila (tenta até conseguir)."""
        for op in self._writes.values():
            op.cancelled = True
        self._writes.clear()
        return self._push(WriteOp(OP_PURGE))

    # ---------------------------------------------------------------- execução

    async def _apply(self, op: WriteOp) -> None:
        if op.kind == OP_INSERT:
            await self._backend.insert(op.doc or {})
        elif op.kind == OP_REPLACE:
            await self._backend.replace(op.doc or {})
        elif op.kind == OP_DELETE:
            await self._backend.delete_one(op.doc_id or "")
        elif op.kind == OP_PURGE:
            await self._backend.purge()
            try:  # o ``drop`` do Mongo leva os índices (TTL incluído): voltam já, sem esperar o reinício; a purga não se repete
                await self._wait_for(self._backend.ensure_indexes(), self._index_timeout_s)
            except Exception as exc:  # noqa: BLE001 - melhor esforço (prazo incluído); só o tipo vai ao log; cancelamento sobe
                logger.warning("Sessões do painel: índices não recriados depois da purga (%s)", type(exc).__name__)
        else:
            await self._backend.delete_users(op.user_ids)

    def _detach(self, op: WriteOp) -> None:
        """A operação começou: uma gravação ou um delete novo do mesmo ``_id`` entra no fim da fila, depois desta."""
        book = self._deletes if op.kind == OP_DELETE else self._writes
        if op.doc_id is not None and book.get(op.doc_id) is op:
            del book[op.doc_id]

    async def _run(self) -> None:
        while True:
            if not self._queue:
                self._wake.clear()
                await self._wake.wait()
                continue
            op = self._queue[0]
            if not op.cancelled:
                self._detach(op)
                await self._attempt(op)
            self._queue.popleft()
            op.finish()

    async def _attempt(self, op: WriteOp) -> None:
        attempts, delay = 0, BACKOFF_FIRST_S
        while True:
            try:
                await self._apply(op)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log; a ordem da fila se mantém
                attempts += 1
                op.mark_attempt(False)
                if attempts == 1:
                    logger.warning(
                        "Sessões do painel: falha ao gravar no banco (%s); nova tentativa", type(exc).__name__
                    )
                elif (
                    attempts % STUCK_WARNING_EVERY == 0
                ):  # a fila está parada: a operação avisa, sempre só com contagens
                    logger.warning(
                        "Sessões do painel: banco recusa há %d tentativas (%s); %d delete(s) pendente(s) na fila",
                        attempts,
                        type(exc).__name__,
                        self.pending_deletes,
                    )
                if not op.is_delete and attempts >= MAX_WRITE_ATTEMPTS:
                    logger.warning("Sessões do painel: gravação descartada após %d tentativas", attempts)
                    return
                await self._sleep(delay)
                delay = min(delay * 2, BACKOFF_MAX_S)
                continue
            op.mark_attempt(True)
            return

    async def _wait_all(self, ops: list[WriteOp], timeout: float) -> bool:
        waiting = [op.done.wait() for op in ops if not op.done.is_set()]
        if not waiting:
            return True
        try:
            await asyncio.wait_for(asyncio.gather(*waiting), timeout)
        except TimeoutError:
            return False
        return True

    async def wait_done(self, op: WriteOp, timeout: float) -> bool:
        """Espera só ``op`` (até ``timeout``); ``False`` se não terminou. Com o gravador parado não espera."""
        if op.done.is_set():
            return True
        if self._task is None or self._task.done():
            return False
        return await self._wait_all([op], timeout)

    async def drain(self, timeout: float) -> int:
        """Desligamento: espera a fila esvaziar (até ``timeout``), para a tarefa e devolve quantas operações ficaram."""
        await self._wait_all(list(self._queue), timeout)
        left = self.pending
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        return left


async def wait_attempt(op: WriteOp, timeout: float) -> bool:
    """O resultado da primeira tentativa de ``op`` (falso também se ela não rodou em ``timeout``)."""
    try:
        await asyncio.wait_for(op.attempted.wait(), timeout)
    except TimeoutError:
        return False
    return op.first_ok is True


# ================================================================================================== fachada


class SessionPersistence:
    """O que o ``SessionStore`` usa: assina e grava registros, apaga e lê a coleção uma vez."""

    def __init__(
        self,
        backend: SessionBackend,
        key: bytes,
        *,
        source: str,
        load_timeout_s: float,
        sleep: Sleep = asyncio.sleep,
        wait_for: WaitFor = asyncio.wait_for,
    ) -> None:
        self.backend = backend
        self.key = key
        self.source = source  # só o NOME da variável do segredo (vai ao log)
        self._load_timeout_s = max(LOAD_TIMEOUT_FLOOR_S, float(load_timeout_s))
        self.writer = SessionWriter(backend, sleep=sleep, index_timeout_s=self._load_timeout_s, wait_for=wait_for)
        self.skipped = 0  # registros que não viraram documento (teto de tamanho ou formato)

    def start(self) -> None:
        self.writer.start()

    def _document(self, record: SessionRecord, ttl_ms: int, idle_ms: int) -> Optional[dict[str, Any]]:
        try:
            doc = seal(record, self.key)
        except RecordError:
            self.skipped += 1
            logger.warning("Sessões do painel: %d sessão(ões) só em memória (registro recusado)", self.skipped)
            return None
        ends = expires_ms(record.created_ms, record.last_seen_ms, ttl_ms, idle_ms)
        doc[EXPIRES_FIELD] = datetime.fromtimestamp(ends / MS, UTC)
        return doc

    def save_new(self, record: SessionRecord, ttl_ms: int, idle_ms: int) -> None:
        doc = self._document(record, ttl_ms, idle_ms)
        if doc is not None:
            self.writer.write(OP_INSERT, doc)

    def save_seen(self, record: SessionRecord, ttl_ms: int, idle_ms: int) -> None:
        doc = self._document(record, ttl_ms, idle_ms)
        if doc is not None:
            self.writer.write(OP_REPLACE, doc)

    def delete(self, id_hash: str) -> WriteOp:
        return self.writer.delete(id_hash)

    def purge(self) -> WriteOp:
        return self.writer.purge()

    def delete_users(self, user_ids: Sequence[str]) -> list[WriteOp]:
        ids = sorted({str(user_id) for user_id in user_ids})
        return [self.writer.delete_users(ids[i : i + USERS_PER_DELETE]) for i in range(0, len(ids), USERS_PER_DELETE)]

    async def ensure_indexes(self) -> None:
        try:
            await asyncio.wait_for(self.backend.ensure_indexes(), self._load_timeout_s)
        except Exception as exc:  # noqa: BLE001 - sem índice o TTL não limpa; o resto funciona
            logger.warning("Sessões do painel: índices não criados (%s)", type(exc).__name__)

    async def read_all(self) -> Optional[list[Any]]:
        """A carga única da subida; ``None`` com banco ilegível ou lento (fail closed, sem nova tentativa)."""
        try:
            return await asyncio.wait_for(self.backend.load(LOAD_LIMIT), self._load_timeout_s)
        except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Sessões do painel: carga falhou (%s); todos começam deslogados", type(exc).__name__)
            return None

    async def close(self, timeout: float) -> int:
        return await self.writer.drain(timeout)


# ================================================================================================== ligação


def session_key(secret: str, epoch: int) -> bytes:
    """A chave do MAC: subchave derivada (nunca o segredo cru), com a época (C6) no rótulo."""
    return derive_key(secret, KEY_PURPOSE.format(epoch=int(epoch))).encode("ascii")


def _mongo_timeout(pool: Any) -> float:
    config = getattr(pool, "config", None) or {}
    return float(config.get("MONGO_TIMEOUT") or DEFAULT_MONGO_TIMEOUT_S)


def backend_for(pool: Any) -> Optional[SessionBackend]:
    """O Mongo do pool (coleção crua) ou o arquivo local do self-host; ``None`` sem banco (testes, relé sem banco)."""
    try:
        database = getattr(pool, "database", None)
    except Exception:  # noqa: BLE001 - pool incompleto: sem persistência
        return None
    collection = getattr(database, "panel_sessions_collection", None)
    if callable(collection):
        return MongoSessionBackend(collection(), timeout_s=_mongo_timeout(pool))
    from empiremuse.utils.db import LocalDatabase  # tardio: importar o painel não carrega o banco

    if isinstance(database, LocalDatabase):
        if not LOCAL_FILE_SUPPORTED:
            logger.warning(
                "Sessões do painel: arquivo local só em sistemas POSIX; use o MongoDB para persistir as sessões"
            )
            return None
        from empiremuse import paths

        return FileSessionBackend(paths.RUNTIME_DIR / LOCAL_DIR)
    return None


def build_persistence(
    pool: Any, *, source: str, secret: str, epoch: int, sleep: Sleep = asyncio.sleep
) -> Optional[SessionPersistence]:
    backend = backend_for(pool)
    if backend is None:
        return None
    return SessionPersistence(
        backend, session_key(secret, epoch), source=source, load_timeout_s=_mongo_timeout(pool), sleep=sleep
    )


async def purge_with_retry(backend: SessionBackend, *, sleep: Sleep = asyncio.sleep) -> bool:
    """``PANEL_SESSION_PERSIST=false``: apaga a coleção (ou o arquivo). Banco fora = tenta de novo e avisa (T19)."""
    delay = BACKOFF_FIRST_S
    for attempt in range(1, PURGE_ATTEMPTS + 1):
        try:
            await backend.purge()
        except Exception as exc:  # noqa: BLE001 - só o tipo
            logger.warning(
                "Sessões do painel: purga falhou (%s), tentativa %d de %d", type(exc).__name__, attempt, PURGE_ATTEMPTS
            )
            if attempt < PURGE_ATTEMPTS:
                await sleep(delay)
                delay = min(delay * 2, BACKOFF_MAX_S)
            continue
        logger.info("Sessões do painel: persistência desligada; sessões guardadas apagadas.")
        return True
    logger.warning("Sessões do painel: purga não concluída; o TTL do banco limpa o resto (no local, apague o arquivo).")
    return False
