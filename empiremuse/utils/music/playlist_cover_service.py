"""O ícone da playlist pela capa (PI-60), um serviço por processo (``pool.playlist_covers``).

- **Resolvedor (§1.1):** ``playlist_emoji(bot, guild_id, playlist)`` é síncrono e nunca espera busca nem upload: capa DESTE bot (se a
  função vale para o servidor, a chave não está bloqueada e o emoji está no índice do app) > ``icon`` Unicode > emoji da plataforma. Com
  ``PLAYLIST_COVER_OVER_ICON`` falso (D1), o ``icon`` vem antes da capa. O que falta é agendado.
- **Ligar (IC4a, D3):** ``PLAYLIST_COVER_EMOJI`` (padrão desligada) e a lista do dono em ``cover_guilds``; só servidor ``allowed`` busca,
  cria ou mostra capa. Desligada: o coletor entra em modo expurgo e apaga os ``plc_*`` de cada app, 50 por ciclo.
- **Busca (§4.3):** fila própria, uma de cada vez; o estado vai para ``playlist_covers`` (banco primeiro, memória depois) e a origem para
  ``cover_refs``. Chave em ``cover_blocklist`` nunca vira emoji, venha de qual servidor vier.
- **Coletor (IC6):** varredura completa (estados, servidores, lista do dono, bloqueios e referências) ou nada; só então apaga órfãos,
  depois de 10 min sem referência, com rechecagem antes de cada delete, por id da listagem recém-lida e no máximo 50 por ciclo.
- **Log (I-T10):** só códigos e contagens; nunca URL, ``thumbnail_url``, corpo, nome de playlist ou servidor, nem ``cover_key`` com id
  de servidor.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any, Optional

import disnake
from cachetools import LRUCache

from empiremuse.rules.cover import COVER_CACHE_BYTES
from empiremuse.rules.playlist_cover import (
    CoverState,
    Listed,
    choose_emoji,
    classify,
    key_of,
    name_hash,
    needs_fetch,
    plan_collection,
    state_id,
    still_deletable,
    url_hash,
)
from empiremuse.rules.playlists import SCOPE_JUKEBOX, Playlist, from_doc
from empiremuse.utils.db import DBModel
from empiremuse.utils.music.app_emojis import _kind
from empiremuse.utils.music.cover_fetch import CoverError
from empiremuse.utils.music.playlist_cover_emojis import AppCoverEmojis, app_for, ensure_app, registry
from empiremuse.utils.music.playlist_cover_icon import IconError, render_icon
from empiremuse.utils.music.playlist_cover_source import PlaylistCoverSource
from empiremuse.utils.music.playlist_cover_store import ALLOWED, CoverStore, RefRecord

logger = logging.getLogger(__name__)

SERVERS_DB = "global"
COLLECT_EVERY_S = 300.0
FIRST_COLLECT_S = 120.0


class ScanFailed(Exception):
    """A varredura de referências não foi completa: o ciclo não apaga nada."""


def _guild_names(docs: list[dict]) -> tuple[dict[int, set[tuple[str, str]]], set[int]]:
    """``({servidor: {(escopo, hash do nome)}}, servidores com lista ilegível)`` dos documentos únicos. Lista ilegível = servidor
    desconhecido: os estados dele contam como referenciados (nunca apagar por dúvida)."""
    names: dict[int, set[tuple[str, str]]] = {}
    unknown: set[int] = set()
    for doc in docs:
        raw_id = doc.get("_id")
        if not isinstance(raw_id, str) or not raw_id.isdecimal():
            continue
        gid = int(raw_id)
        raws = doc.get("playlists")
        if raws is not None and not isinstance(raws, list):
            unknown.add(gid)
            continue
        items = (from_doc(raw) for raw in raws or [])
        names[gid] = {(item.scope, name_hash(item.name)) for item in items if item is not None}
    return names, unknown


class PlaylistCoverService:
    def __init__(
        self,
        pool: Any,
        *,
        store: Optional[CoverStore] = None,
        source: Optional[PlaylistCoverSource] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        config = getattr(pool, "config", {}) or {}
        self.pool = pool
        self.enabled = bool(config.get("PLAYLIST_COVER_EMOJI", False))
        self.cover_over_icon = bool(config.get("PLAYLIST_COVER_OVER_ICON", True))
        self.store = store or CoverStore(pool.database)
        self.source = source or PlaylistCoverSource()
        self._clock = clock
        self.states: dict[str, CoverState] = {}
        self.blocked: set[str] = set()
        self.guilds: dict[int, str] = {}
        self.loaded = False
        self.png: LRUCache[str, bytes] = LRUCache(maxsize=COVER_CACHE_BYTES, getsizeof=len)
        self._jobs: asyncio.Queue[tuple[int, str, str, str]] = asyncio.Queue()
        self._fetching: set[str] = set()
        self._unreferenced_since: dict[str, float] = {}
        self._rebuilt_at: dict[str, float] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    # ------------------------------------------------------------------ carga e ciclo de vida

    async def load(self) -> bool:
        """Estados, lista do dono e bloqueios para a memória. Falha do banco: tudo na reserva até a próxima tentativa."""
        try:
            states, bad = await self.store.states()
            guilds = await self.store.guilds()
            blocked = set(await self.store.blocklist())
        except Exception as error:  # noqa: BLE001 - sem o estado a função só fica na reserva
            logger.warning("Capas: carga falhou (db, %s)", _kind(error))
            return False
        self.states, self.guilds, self.blocked, self.loaded = states, guilds, blocked, True
        if bad:
            logger.warning("Capas: %d estados ilegíveis ignorados", bad)
        return True

    def start(self) -> None:
        self._spawn("loop", self._loop())

    def _spawn(self, name: str, coro: Any) -> None:
        task = self._tasks.get(name)
        if task is not None and not task.done():
            coro.close()
            return
        self._tasks[name] = asyncio.get_running_loop().create_task(coro)

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def _loop(self) -> None:
        await asyncio.sleep(FIRST_COLLECT_S)
        while True:
            if not self.loaded:
                await self.load()
            try:
                await self.collect()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - o ciclo seguinte tenta de novo
                logger.warning("Capas: ciclo do coletor falhou (%s)", _kind(error))
            await asyncio.sleep(COLLECT_EVERY_S)

    async def register_bot(self, bot: Any) -> None:
        """No READY: o gerente do app do bot relê a listagem e o uso gravado, e a fila de criação dele começa a rodar."""
        app = ensure_app(bot)
        if app is None:
            return
        async with app.lock:
            if not app.ready:
                try:
                    listing = await app.refresh()
                    app.reindex(listing, await self.store.usage(app.application_id))
                except Exception as error:  # noqa: BLE001 - sem índice o app só usa a reserva
                    logger.warning("Capas: índice do app não carregado (%s)", _kind(error))
        self._spawn(f"drain:{app.application_id}", self._drain(app))

    # ------------------------------------------------------------------ resolvedor (§1.1)

    def guild_enabled(self, guild_id: int) -> bool:
        """O único ponto do rollout (D3): chave global ligada, estado carregado e servidor ``allowed`` na lista do dono."""
        return self.enabled and self.loaded and self.guilds.get(int(guild_id)) == ALLOWED

    def is_blocked(self, key: str) -> bool:
        return key in self.blocked

    def cover_emoji(self, bot: Any, guild_id: int, playlist: Playlist) -> Optional[str]:
        """O ``<:plc_x:id>`` deste bot para a playlist, ou ``None``. Nunca espera: agenda a busca ou a criação que faltar."""
        if playlist.scope != SCOPE_JUKEBOX or not self.guild_enabled(guild_id):
            return None
        sid = state_id(guild_id, playlist.scope, playlist.name)
        state = self.states.get(sid)
        if needs_fetch(state, url_hash(playlist.url), self._clock()):
            self.schedule(guild_id, playlist)
        if state is None or state.cover_key is None or state.cover_key in self.blocked:
            return None
        app = app_for(bot)
        if app is None or not app.ready:
            return None
        value = app.emoji(state.cover_key)
        if value is None:
            self._enqueue(app, guild_id, state.cover_key)
        return value

    def resolve(self, bot: Any, guild_id: Optional[int], playlist: Playlist, platform_emoji: str) -> str:
        cover = self.cover_emoji(bot, guild_id, playlist) if guild_id is not None else None
        return choose_emoji(cover, playlist.icon, platform_emoji, cover_over_icon=self.cover_over_icon)

    # ------------------------------------------------------------------ busca (§2, §3, §4.3)

    def schedule(self, guild_id: int, playlist: Playlist) -> None:
        sid = state_id(guild_id, playlist.scope, playlist.name)
        if sid in self._fetching:
            return
        self._fetching.add(sid)
        self._jobs.put_nowait((int(guild_id), playlist.scope, playlist.name, playlist.url))
        self._spawn("fetch", self._fetch_loop())

    def playlists_changed(self, guild_id: int) -> None:
        """Gancho da escrita das playlists (criar, editar, importar): agenda as que precisam de busca, em segundo plano."""
        if self.guild_enabled(guild_id):
            self._spawn(f"changed:{guild_id}", self._changed(int(guild_id)))

    async def _changed(self, guild_id: int) -> None:
        try:
            playlists = await self.pool.servers.playlists.list(guild_id, scope=SCOPE_JUKEBOX)
        except Exception as error:  # noqa: BLE001 - o próximo render agenda
            logger.warning("Capas: lista do servidor indisponível (%s)", _kind(error))
            return
        now = self._clock()
        for playlist in playlists:
            state = self.states.get(state_id(guild_id, playlist.scope, playlist.name))
            if needs_fetch(state, url_hash(playlist.url), now):
                self.schedule(guild_id, playlist)

    async def _fetch_loop(self) -> None:
        while True:
            guild_id, scope, name, url = await self._jobs.get()
            try:
                await self.fetch(guild_id, scope, name, url)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - uma playlist que falha não para a fila
                logger.warning("Capas: busca falhou (internal, %s)", _kind(error))
            finally:
                self._fetching.discard(state_id(guild_id, scope, name))

    async def build(self, url: str) -> tuple[Optional[str], str]:
        """``(cover_key, "ok")`` com o PNG no cache, ou ``(None, código)``."""
        source = classify(url)
        if source is None:
            return None, "source"
        try:
            icon = render_icon(await self.source.pixels(source))
        except (CoverError, IconError) as error:
            return None, error.code
        except TimeoutError:
            return None, "deadline"
        except OSError:
            return None, "network"
        self.png[icon.cover_key] = icon.png
        return icon.cover_key, "ok"

    async def fetch(self, guild_id: int, scope: str, name: str, url: str) -> Optional[str]:
        """Busca, desenha e grava a capa de uma playlist; devolve a ``cover_key`` (ou ``None``: reserva)."""
        now = self._clock()
        sid, uhash = state_id(guild_id, scope, name), url_hash(url)
        if not self.guild_enabled(guild_id) or not needs_fetch(self.states.get(sid), uhash, now):
            return self.states[sid].cover_key if sid in self.states else None
        key, code = await self.build(url)
        if key is not None and key in self.blocked:
            key, code = None, "blocked"
        state = CoverState(int(guild_id), scope, name_hash(name), uhash, key, now, now)
        await self.store.save_state(sid, state)  # banco primeiro: a memória nunca fica à frente do que foi gravado
        self.states[sid] = state
        if key is None:
            logger.info("Capas: playlist sem capa (%s)", code)
            return None
        await self._add_ref(key, int(guild_id), now)
        self._enqueue_everywhere(int(guild_id), key)
        return key

    async def _add_ref(self, key: str, guild_id: int, now: float) -> None:
        record = await self.store.ref(key)
        if record is None:
            record = RefRecord(frozenset({guild_id}), guild_id, now, now)
        elif guild_id in record.guilds:
            return
        else:
            record = record._replace(guilds=record.guilds | {guild_id}, changed_at=now)
        await self.store.save_ref(key, record)

    # ------------------------------------------------------------------ criação (IC5)

    def _enqueue(self, app: AppCoverEmojis, guild_id: int, key: str) -> None:
        code = app.enqueue(guild_id, key)
        if code is not None:
            logger.info("Capas: criação adiada (%s)", code)
        self._spawn(f"drain:{app.application_id}", self._drain(app))

    def _enqueue_everywhere(self, guild_id: int, key: str) -> None:
        """Enfileira a criação em cada app do pool que tem bot no servidor (o emoji só aparece em mensagem do próprio app)."""
        for app in list(registry().values()):
            if app.bot is not None and app.ready and app.bot.get_guild(guild_id) is not None:
                self._enqueue(app, guild_id, key)

    async def _drain(self, app: AppCoverEmojis) -> None:
        while True:
            await app.wake.wait()
            app.wake.clear()
            while (item := app.next_item()) is not None:
                wait = app.hour_wait()
                if wait > 0:
                    await asyncio.sleep(wait)
                code = await app.create(item[0], item[1], self.png_for, self.live_keys, self.is_blocked)
                if code not in ("created", "exists"):
                    logger.info("Capas: emoji não criado (%s)", code)

    async def png_for(self, key: str) -> Optional[bytes]:
        """O PNG da chave: do cache, ou desenhado de novo a partir de uma playlist que a usa (no máximo 1 vez por hora por chave)."""
        if (png := self.png.get(key)) is not None:
            return png
        now = self._clock()
        if now - self._rebuilt_at.get(key, -3600.0) < 3600.0:
            return None
        self._rebuilt_at[key] = now
        for state in [s for s in self.states.values() if s.cover_key == key]:
            playlist = await self._playlist_of(state)
            if playlist is not None:
                built, _code = await self.build(playlist.url)
                return self.png.get(key) if built == key else None
        return None

    async def _playlist_of(self, state: CoverState) -> Optional[Playlist]:
        try:
            playlists = await self.pool.servers.playlists.list(state.guild_id, scope=state.scope)
        except Exception:  # noqa: BLE001 - sem a lista, sem bytes
            return None
        return next((p for p in playlists if name_hash(p.name) == state.name_hash), None)

    def live_keys(self) -> frozenset[str]:
        """As chaves em uso pela memória (servidor liberado, não bloqueada). O coletor soma a varredura completa a isto."""
        return frozenset(
            s.cover_key
            for s in self.states.values()
            if s.cover_key is not None and s.cover_key not in self.blocked and self.guilds.get(s.guild_id) == ALLOWED
        )

    # ------------------------------------------------------------------ coletor (IC6)

    def _bot_in_guild(self, guild_id: int) -> bool:
        return any(bot.get_guild(guild_id) is not None for bot in self.pool.get_all_bots())

    async def _scan(self, now: float) -> frozenset[str]:
        """A varredura COMPLETA: qualquer erro levanta ``ScanFailed`` (nunca vira "sem referência")."""
        try:
            states, _bad = await self.store.states()
            guilds = await self.store.guilds()
            blocked = set(await self.store.blocklist())
            docs = list(await self.pool.database.query_data(db_name=DBModel.servers, collection=SERVERS_DB))
            refs = await self.store.refs()
        except Exception as error:
            raise ScanFailed(_kind(error)) from error
        names, unknown = _guild_names([dict(doc) for doc in docs])
        orphans = [
            sid
            for sid, s in states.items()
            if s.guild_id not in unknown and (s.scope, s.name_hash) not in names.get(s.guild_id, set())
        ]
        for sid, mine in self.states.items():  # gravado por esta memória depois da leitura: o mais novo vale
            if sid not in states or mine.fetched_at > states[sid].fetched_at:
                states[sid] = mine
        alive = {sid: s for sid, s in states.items() if sid not in orphans}
        self.states, self.guilds, self.blocked = alive, guilds, blocked
        usage: dict[str, set[int]] = {}
        for s in alive.values():
            if (
                s.cover_key
                and s.cover_key not in blocked
                and guilds.get(s.guild_id) == ALLOWED
                and self._bot_in_guild(s.guild_id)
            ):
                usage.setdefault(s.cover_key, set()).add(s.guild_id)
        try:
            await self.store.delete_states(orphans)
            await self._reconcile_refs(refs, usage, now)
        except Exception as error:
            raise ScanFailed(_kind(error)) from error
        return frozenset(usage)

    async def _reconcile_refs(self, refs: dict[str, RefRecord], usage: dict[str, set[int]], now: float) -> None:
        """``cover_refs`` = quem usa cada chave agora (o primeiro servidor e a data ficam)."""
        for key, guilds in usage.items():
            old = refs.get(key)
            if old is None:
                first = min(guilds)
                await self.store.save_ref(key, RefRecord(frozenset(guilds), first, now, now))
            elif old.guilds != guilds:
                await self.store.save_ref(key, old._replace(guilds=frozenset(guilds), changed_at=now))
        gone = [key for key in refs if key not in usage and key not in self.blocked]
        await self.store.delete_refs(gone)

    async def collect(self) -> int:
        """Um ciclo do coletor; devolve quantos ``plc_*`` apagou."""
        now = self._clock()
        if not self.enabled:
            return await self._purge(now)
        try:
            live = await self._scan(now)
        except ScanFailed as error:
            logger.warning("Capas: varredura incompleta, nada apagado (scan, %s)", error)
            return 0
        deleted = 0
        for app in list(registry().values()):
            if app.bot is not None:
                deleted += await self._collect_app(app, live, now)
        await self._flush_usage()
        if deleted:
            logger.info("Capas: %d emojis órfãos apagados", deleted)
        return deleted

    async def _listing(self, app: AppCoverEmojis) -> Optional[list[Listed]]:
        try:
            return await app.refresh()
        except Exception as error:  # noqa: BLE001 - sem listagem recém-lida, nada é apagado neste app
            logger.warning("Capas: listagem do app falhou (list, %s)", _kind(error))
            return None

    async def _delete(self, app: AppCoverEmojis, item: Listed) -> bool:
        try:
            await app.bot.http.delete_app_emoji(app.application_id, item.emoji_id)
        except disnake.HTTPException as error:
            logger.warning("Capas: delete falhou (delete, %s)", _kind(error))
            return False
        app.drop([item.name])
        return True

    async def _collect_app(self, app: AppCoverEmojis, live: frozenset[str], now: float) -> int:
        async with app.lock:
            listing = await self._listing(app)
            if listing is None:
                return 0
            for item in listing:
                key = key_of(item.name) or ""
                if key in live:
                    self._unreferenced_since.pop(key, None)
                else:
                    self._unreferenced_since.setdefault(key, now)
            listed = frozenset(item.emoji_id for item in listing)
            deleted = 0
            for item in plan_collection(listing, live, self._unreferenced_since, now, purge=False):
                if not still_deletable(item, live | self.live_keys(), listed, self._clock()):
                    continue  # ganhou referência depois da varredura
                if not await self._delete(app, item):
                    break
                deleted += 1
            return deleted

    async def _purge(self, now: float) -> int:
        """Modo expurgo (chave global desligada): todos os ``plc_*`` de cada app, 50 por ciclo, sem exigir órfão."""
        deleted = 0
        for app in list(registry().values()):
            if app.bot is None:
                continue
            async with app.lock:
                listing = await self._listing(app)
                for item in plan_collection(listing or [], None, {}, now, purge=True):
                    if not await self._delete(app, item):
                        break
                    deleted += 1
        if deleted:
            logger.info("Capas: expurgo apagou %d emojis", deleted)
        return deleted

    async def _flush_usage(self) -> None:
        for app in list(registry().values()):
            usage = app.usage_to_flush()
            if usage is None:
                continue
            try:
                await self.store.save_usage(app.application_id, usage)
            except Exception as error:  # noqa: BLE001 - só o LRU perde precisão
                logger.warning("Capas: uso não gravado (db, %s)", _kind(error))

    # ------------------------------------------------------------------ comandos do dono (IC4)

    async def block_key(self, key: str, reason: str) -> tuple[int, int]:
        """Bloqueia a capa: lista durável primeiro, depois zera o ``cover_key`` das playlists e apaga o emoji em TODOS os apps.
        Devolve ``(apagados, apps que falharam)``; o erro do banco sobe (o dono precisa saber que não valeu)."""
        now = self._clock()
        record = await self.store.ref(key)
        await self.store.block(key, reason, record.guilds if record else (), now)
        self.blocked.add(key)
        self.png.pop(key, None)
        for sid, state in list(self.states.items()):
            if state.cover_key == key:
                cleared = state._replace(cover_key=None)
                await self.store.save_state(sid, cleared)
                self.states[sid] = cleared
        deleted = failed = 0
        for app in list(registry().values()):
            if app.bot is None:
                continue
            async with app.lock:
                listing = await self._listing(app)
                if listing is None:
                    failed += 1
                    continue
                for item in listing:
                    if key_of(item.name) == key and await self._delete(app, item):
                        deleted += 1
        return deleted, failed

    async def unblock_key(self, key: str) -> bool:
        removed = await self.store.unblock(key)
        self.blocked.discard(key)
        return bool(removed)

    async def set_guild(self, guild_id: int, status: Optional[str]) -> None:
        """``allowed``, ``blocked`` ou ``None`` (sai da lista). Bloquear ou tirar faz as playlists caírem na reserva já; o coletor limpa."""
        if status is None:
            await self.store.remove_guild(guild_id)
            self.guilds.pop(int(guild_id), None)
            return
        await self.store.set_guild(guild_id, status, self._clock())
        self.guilds[int(guild_id)] = status

    async def origin(self, key: str) -> Optional[RefRecord]:
        return await self.store.ref(key)


def playlist_emoji(bot: Any, guild_id: Optional[int], playlist: Playlist, platform_emoji: str) -> str:
    """O emoji da opção de playlist no select (S1 a S4). Sem o serviço: ``icon`` > plataforma, como antes."""
    service = getattr(getattr(bot, "pool", None), "playlist_covers", None)
    if not isinstance(service, PlaylistCoverService):
        return playlist.icon or platform_emoji
    return service.resolve(bot, guild_id, playlist, platform_emoji)
