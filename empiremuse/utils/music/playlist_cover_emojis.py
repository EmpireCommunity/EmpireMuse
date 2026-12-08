"""Os emojis ``plc_*`` de UMA aplicação (IC5, IC6, I-T7, I-T8): índice, fila de criação, cota e despejo.

- **Chave por ``application_id``** (vindo só do READY), não por objeto de bot: dois ``BotCore`` com o mesmo token dividem o mesmo
  gerente, a mesma trava e a mesma fila (``registry``).
- **Índice:** relido da listagem do app (``GET .../emojis``); só nomes ``^plc_[0-9a-f]{20}$`` com id inteiro entram. O instante de
  criação sai do próprio id (snowflake).
- **Fila:** serial, no máximo 60 criações por hora, em rodízio por servidor (uma de cada servidor por vez), com orçamento de 100 por
  servidor por dia, deduplicação de voo por chave, até 3 tentativas por chave por dia e 1 h antes de recriar uma chave despejada.
- **Cota:** no teto (1800) despeja primeiro os órfãos, depois o menor ``last_used``; nunca um criado há menos de 1 h. Delete só por id.
- **Antes do upload:** quem chama passa ``refuse`` (a chave bloqueada na memória ou na lista durável, ou fora das chaves em uso, não
  sobe), conferido de novo com a trava tomada.
- **Respostas:** ``429`` devolve a chave para a frente e espera o ``retry_after`` (com teto) FORA da trava; ``400``/50035 só vira
  ``name_taken`` se a listagem recém-lida tem o nome (adota o id); senão conta tentativa como qualquer outra falha. Nunca ``PATCH``.
  O log leva só códigos e contagens (exceção só por tipo e status).
- **Mudanças:** cada ``plc_*`` que entra ou sai do índice (criado, despejado, apagado) vai para ``take_changed``, e o serviço redesenha
  as mensagens dos servidores que o usam.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, Optional

import disnake

from empiremuse.rules.playlist_cover import (
    CREATIONS_PER_HOUR,
    DAY_S,
    EMOJI_MAX_BYTES,
    GUILD_DAILY_BUDGET,
    LAST_USED_WRITE_S,
    PLC_CAP,
    RECREATE_COOLDOWN_S,
    UPLOAD_TRIES_PER_DAY,
    IndexEntry,
    Listed,
    is_plc_name,
    key_of,
    pick_evictions,
    plc_name,
    snowflake_ms,
)
from empiremuse.utils.music.app_emojis import APP_EMOJI_RE, error_kind, retry_delay

logger = logging.getLogger(__name__)

HOUR_S = 3600.0
NAME_EXISTS_CODE = 50035

PngFor = Callable[[str], Awaitable[Optional[bytes]]]
Refuse = Callable[[str], Awaitable[Optional[str]]]
Sleep = Callable[[float], Awaitable[object]]


def listed_items(remote: Iterable[Any]) -> list[Listed]:
    """Os ``plc_*`` (nome exato, id inteiro, estático) de uma listagem do app; o resto (estáticos do bot, ``plc_X``) é ignorado."""
    found: list[Listed] = []
    for item in remote or ():
        name, emoji_id = getattr(item, "name", None), getattr(item, "id", None)
        if not is_plc_name(name) or getattr(item, "animated", False):
            continue
        if isinstance(emoji_id, bool) or not isinstance(emoji_id, int) or emoji_id <= 0:
            continue
        found.append(Listed(name, emoji_id))  # type: ignore[arg-type]
    return found


class AppCoverEmojis:
    def __init__(
        self, application_id: int, *, clock: Callable[[], float] = time.time, sleep: Sleep = asyncio.sleep
    ) -> None:
        self.application_id = int(application_id)
        self.bot: Any = None
        self.index: dict[str, IndexEntry] = {}
        self.ready = False
        self.lock = asyncio.Lock()  # listagem, criação, despejo e coleta deste app
        self._clock, self._sleep = clock, sleep
        self._queues: dict[int, deque[str]] = {}
        self._rotation: deque[int] = deque()
        self._queued: set[str] = set()
        self._inflight: set[str] = set()
        self._created: deque[float] = deque()
        self._guild_day: dict[tuple[int, int], int] = {}
        self._tries: dict[tuple[str, int], int] = {}
        self._evicted: dict[str, float] = {}
        self._flushed: dict[str, float] = {}
        self._dirty = False
        self._retry_wait = 0.0
        self._changed: set[str] = set()
        self.wake = asyncio.Event()

    # ------------------------------------------------------------------ índice

    def _day(self) -> int:
        return int(self._clock() // DAY_S)

    def reindex(self, listing: list[Listed], usage: Optional[dict[str, int]] = None) -> None:
        """O índice passa a ser exatamente a listagem recém-lida (o ``last_used`` conhecido é mantido)."""
        known = {name: entry.last_used_ms for name, entry in self.index.items()}
        known.update(usage or {})
        index: dict[str, IndexEntry] = {}
        for item in listing:
            created = snowflake_ms(item.emoji_id)
            index[item.name] = IndexEntry(item.emoji_id, created, max(created, known.get(item.name, created)))
        if self.ready:  # outro processo criou ou apagou: as mensagens que mostram essas chaves mudam
            self._changed.update(key_of(name) or "" for name in set(self.index) ^ set(index))
        self.index = index
        self.ready = True

    async def refresh(self) -> list[Listed]:
        """Relê a listagem do app (erro sobe) e refaz o índice. Chame com ``lock`` tomado."""
        listing = listed_items(await self.bot.fetch_application_emojis())
        self.reindex(listing)
        return listing

    def emoji(self, key: str) -> Optional[str]:
        """``<:plc_x:id>`` deste app, ou ``None``. Marca o uso (gravado no banco no máximo a cada 10 min por emoji)."""
        name = plc_name(key)
        entry = self.index.get(name)
        if entry is None:
            return None
        value = f"<:{name}:{int(entry.emoji_id)}>"
        if not APP_EMOJI_RE.match(value):
            return None
        now_ms = int(self._clock() * 1000)
        self.index[name] = entry._replace(last_used_ms=now_ms)
        if self._clock() - self._flushed.get(name, 0.0) >= LAST_USED_WRITE_S:
            self._dirty = True
        return value

    def usage_to_flush(self) -> Optional[dict[str, int]]:
        """O ``last_used`` de todos, se algum emoji passou da janela de 10 min desde a última gravação; senão ``None``."""
        if not self._dirty:
            return None
        now = self._clock()
        self._dirty = False
        for name in self.index:
            self._flushed[name] = now
        return {name: entry.last_used_ms for name, entry in self.index.items()}

    def drop(self, names: Iterable[str]) -> None:
        for name in names:
            if self.index.pop(name, None) is not None:
                self._changed.add(key_of(name) or "")

    def take_changed(self) -> frozenset[str]:
        """As chaves que entraram ou saíram do índice desde a última chamada (as mensagens que as mostram precisam ser refeitas)."""
        changed, self._changed = frozenset(self._changed - {""}), set()
        return changed

    def prune(self) -> None:
        """Esquece contadores de dias passados, despejos fora da espera e gravações de uso de emojis que saíram do índice."""
        day, now = self._day(), self._clock()
        self._guild_day = {k: v for k, v in self._guild_day.items() if k[1] >= day}
        self._tries = {k: v for k, v in self._tries.items() if k[1] >= day}
        self._evicted = {k: t for k, t in self._evicted.items() if now - t < RECREATE_COOLDOWN_S}
        self._flushed = {name: t for name, t in self._flushed.items() if name in self.index}

    # ------------------------------------------------------------------ fila

    def pending(self) -> int:
        return len(self._queued)

    def enqueue(self, guild_id: int, key: str) -> Optional[str]:
        """Põe a criação na fila do servidor. Devolve um código quando recusa (``None`` = na fila, ou nada a fazer)."""
        name = plc_name(key)
        if name in self.index or key in self._queued or key in self._inflight:
            return None
        now, day = self._clock(), self._day()
        if now - self._evicted.get(key, -RECREATE_COOLDOWN_S) < RECREATE_COOLDOWN_S:
            return "cooldown"
        if self._guild_day.get((guild_id, day), 0) >= GUILD_DAILY_BUDGET:
            return "budget"
        if self._tries.get((key, day), 0) >= UPLOAD_TRIES_PER_DAY:
            return "tries"
        self._push(guild_id, key, front=False)
        return None

    def _push(self, guild_id: int, key: str, *, front: bool) -> None:
        queue = self._queues.setdefault(guild_id, deque())
        queue.appendleft(key) if front else queue.append(key)
        if guild_id not in self._rotation:
            self._rotation.appendleft(guild_id) if front else self._rotation.append(guild_id)
        self._queued.add(key)
        self.wake.set()

    def next_item(self) -> Optional[tuple[int, str]]:
        """Rodízio por servidor: a próxima chave do servidor da vez, que vai para o fim da roda."""
        while self._rotation:
            gid = self._rotation.popleft()
            queue = self._queues.get(gid)
            if not queue:
                self._queues.pop(gid, None)
                continue
            key = queue.popleft()
            self._queued.discard(key)
            if queue:
                self._rotation.append(gid)
            else:
                self._queues.pop(gid, None)
            return gid, key
        return None

    def hour_wait(self) -> float:
        """Segundos até abrir vaga na janela de 60 criações por hora (0 = pode criar agora)."""
        now = self._clock()
        while self._created and now - self._created[0] >= HOUR_S:
            self._created.popleft()
        if len(self._created) < CREATIONS_PER_HOUR:
            return 0.0
        return HOUR_S - (now - self._created[0])

    # ------------------------------------------------------------------ criação

    async def create(
        self,
        guild_id: int,
        key: str,
        png_for: PngFor,
        live_keys: Callable[[], frozenset[str]],
        refuse: Refuse,
    ) -> str:
        """Uma criação. Devolve um código: ``created``, ``exists``, ou o motivo de não ter criado (``rules.playlist_cover.REASONS``).
        O ``429`` espera o ``retry_after`` depois de soltar a trava (o bloqueio do dono e o coletor deste app não ficam parados)."""
        if (code := await refuse(key)) is not None:
            return code
        if self._guild_day.get((guild_id, self._day()), 0) >= GUILD_DAILY_BUDGET:
            return "budget"
        self._inflight.add(key)
        try:
            png = await png_for(key)
            if png is None:
                return "source"
            if len(png) > EMOJI_MAX_BYTES:
                return "too_big"
            async with self.lock:
                code = await self._create_locked(guild_id, key, png, live_keys, refuse)
        finally:
            self._inflight.discard(key)
        if code == "rate_limited":
            wait, self._retry_wait = self._retry_wait, 0.0
            await self._sleep(wait)
        return code

    async def _create_locked(
        self, guild_id: int, key: str, png: bytes, live_keys: Callable[[], frozenset[str]], refuse: Refuse
    ) -> str:
        if (code := await refuse(key)) is not None:  # o dono pode ter bloqueado durante a busca dos bytes
            return code
        if plc_name(key) in self.index:
            return "exists"
        if not await self._make_room(live_keys()):
            return "cap"
        return await self._upload(guild_id, key, png)

    async def _make_room(self, live: frozenset[str]) -> bool:
        excess = len(self.index) - PLC_CAP + 1
        if excess <= 0:
            return True
        victims = pick_evictions(self.index, live, excess, int(self._clock() * 1000))
        for name in victims:
            entry = self.index[name]
            try:
                await self.bot.http.delete_app_emoji(self.application_id, entry.emoji_id)
            except disnake.HTTPException as error:
                logger.warning("Capas: despejo falhou (%s)", error_kind(error))
                return False
            self.drop([name])
            self._evicted[key_of(name) or ""] = self._clock()
        return len(victims) >= excess

    async def _upload(self, guild_id: int, key: str, png: bytes) -> str:
        name = plc_name(key)
        try:
            item = await self.bot.create_application_emoji(name=name, image=png)
        except disnake.HTTPException as error:
            return await self._upload_failed(guild_id, key, error)
        emoji_id = getattr(item, "id", None)
        if isinstance(emoji_id, bool) or not isinstance(emoji_id, int):
            return "upload"
        now = self._clock()
        created = snowflake_ms(emoji_id)
        self.index[name] = IndexEntry(emoji_id, created, int(now * 1000))
        self._changed.add(key)
        self._created.append(now)
        day_key = (guild_id, self._day())
        self._guild_day[day_key] = self._guild_day.get(day_key, 0) + 1
        return "created"

    async def _upload_failed(self, guild_id: int, key: str, error: disnake.HTTPException) -> str:
        if error.status == 429:
            self._push(guild_id, key, front=True)
            self._retry_wait = retry_delay(error)
            return "rate_limited"
        if error.status == 400 and getattr(error, "code", None) == NAME_EXISTS_CODE and await self._name_listed(key):
            return "name_taken"  # outro processo no mesmo token já criou: o id da listagem foi adotado
        tries_key = (key, self._day())
        self._tries[tries_key] = self._tries.get(tries_key, 0) + 1
        if self._tries[tries_key] < UPLOAD_TRIES_PER_DAY:
            self._push(guild_id, key, front=False)
        logger.warning("Capas: criação falhou (%s)", error_kind(error))
        return "upload"

    async def _name_listed(self, key: str) -> bool:
        """O 50035 é o "corpo inválido" genérico do Discord: só é nome repetido se a listagem recém-lida tem o nome."""
        try:
            await self.refresh()
        except Exception as refetch:  # noqa: BLE001 - sem listagem, conta como falha comum
            logger.warning("Capas: listagem falhou (%s)", error_kind(refetch))
            return False
        return plc_name(key) in self.index


_REGISTRY: dict[int, AppCoverEmojis] = {}


def registry() -> dict[int, AppCoverEmojis]:
    """Os gerentes do processo, por ``application_id``."""
    return _REGISTRY


def app_for(bot: Any) -> Optional[AppCoverEmojis]:
    """O gerente do app do ``bot`` (``application_id`` do READY), ou ``None`` antes do READY."""
    app_id = getattr(bot, "application_id", None)
    if isinstance(app_id, bool) or not isinstance(app_id, int):
        return None
    return _REGISTRY.get(app_id)


def ensure_app(bot: Any) -> Optional[AppCoverEmojis]:
    """Registra o ``bot`` no gerente do app dele (o primeiro bot do app fica como quem chama a API)."""
    app_id = getattr(bot, "application_id", None)
    if isinstance(app_id, bool) or not isinstance(app_id, int):
        return None
    app = _REGISTRY.setdefault(app_id, AppCoverEmojis(app_id))
    if app.bot is None:
        app.bot = bot
    return app
