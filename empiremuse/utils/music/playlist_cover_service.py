"""O ícone da playlist pela capa (PI-60), um serviço por processo (``pool.playlist_covers``).

- **Resolvedor (§1.1):** ``playlist_emoji(bot, guild_id, playlist)`` é síncrono e nunca espera busca nem upload: capa DESTE bot (se a
  função vale para o servidor, a chave não está bloqueada e o emoji está no índice do app) > ``icon`` Unicode > emoji da plataforma. Com
  ``PLAYLIST_COVER_OVER_ICON`` falso (D1), o ``icon`` vem antes da capa. O que falta é agendado.
- **Ligar (IC4a, D3):** ``PLAYLIST_COVER_EMOJI`` (padrão desligada) e a lista do dono em ``cover_guilds``; só servidor ``allowed`` busca,
  cria ou mostra capa. Desligada: o coletor entra em modo expurgo e apaga os ``plc_*`` de cada app, 50 por ciclo.
- **Busca (§4.3):** fila própria, uma de cada vez; o estado vai para ``playlist_covers`` (banco primeiro, memória depois) e a origem para
  ``cover_refs``. Chave em ``cover_blocklist`` nunca vira emoji, venha de qual servidor vier.
- **Coletor (IC6):** varredura completa (estados, servidores, lista do dono, bloqueios e referências, com todos os bots do pool prontos)
  ou nada; só então apaga órfãos, depois de 10 min sem referência e nunca um emoji criado há menos de 1 h, com rechecagem antes de cada
  delete, por id da listagem recém-lida e no máximo 50 por ciclo.
- **Trava do serviço:** a varredura inteira, a gravação da busca e os comandos do dono (gravação no banco mais a memória) passam pela
  mesma ``asyncio.Lock``; a ordem é sempre esta trava e depois a ``app.lock`` de um app, nunca o contrário. Assim a fotografia da
  varredura nunca desfaz um bloqueio feito durante ela, e a chave bloqueada perde o ``cover_key`` em todo estado depois da mescla.
- **Mensagens persistentes:** quando a capa que um servidor mostra muda (chave nova, emoji criado, despejado ou apagado, bloqueio,
  lista do dono), o painel da Jukebox daquele servidor é redesenhado pelo ``refresh_idle`` existente (que já agrupa as edições).
- **Log (I-T10):** só códigos e contagens; nunca URL, ``thumbnail_url``, corpo, nome de playlist ou servidor, nem ``cover_key`` com id
  de servidor.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any, Optional

import aiohttp
import disnake
from cachetools import LRUCache

from empiremuse.rules.cover import COVER_CACHE_BYTES
from empiremuse.rules.playlist_cover import (
    REF_TOMBSTONE_S,
    REFRESH_MIN_S,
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
from empiremuse.utils.music.app_emojis import error_kind
from empiremuse.utils.music.cover_fetch import CoverError
from empiremuse.utils.music.playlist_cover_emojis import AppCoverEmojis, app_for, ensure_app, registry
from empiremuse.utils.music.playlist_cover_icon import IconError, render_icon
from empiremuse.utils.music.playlist_cover_source import PlaylistCoverSource
from empiremuse.utils.music.playlist_cover_store import ALLOWED, BLOCKED, CoverStore, RefRecord

logger = logging.getLogger(__name__)

SERVERS_DB = "global"
COLLECT_EVERY_S = 300.0
FIRST_COLLECT_S = 120.0
WARN_EVERY_S = 600.0  # o mesmo aviso repetido (defeito persistente no resolvedor) sai no máximo uma vez nesta janela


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
        self._retry_at: dict[str, float] = {}  # busca que falhou sem gravar estado: a janela de 1 h vale mesmo assim
        self._tombstones: dict[str, float] = {}  # origem sem uso: chave -> desde quando
        self._purged_clean: set[int] = set()  # apps cuja listagem já veio sem ``plc_*`` no modo expurgo
        self._purge_redrawn = False  # o painel fixo dos servidores com capa é redesenhado uma vez ao entrar no expurgo
        self._paused = False  # coletor parado por bot do pool fora do ar: avisa ao parar e ao voltar, não a cada ciclo
        self._deferred_logged: dict[
            tuple[str, str], float
        ] = {}  # (chave, motivo) da criação adiada já registrada na hora
        self._warned_at: dict[str, float] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._closed = False
        # Varredura, gravação da busca e comandos do dono. Ordem fixa: esta trava e depois a ``app.lock``, nunca o contrário.
        self._state_lock = asyncio.Lock()

    # ------------------------------------------------------------------ carga e ciclo de vida

    async def load(self) -> bool:
        """Estados, lista do dono e bloqueios para a memória. Falha do banco: tudo na reserva até a próxima tentativa."""
        async with self._state_lock:
            try:
                states, bad = await self.store.states()
                guilds = await self.store.guilds()
                blocked = set(await self.store.blocklist())
            except Exception as error:  # noqa: BLE001 - sem o estado a função só fica na reserva
                logger.warning("Capas: carga falhou (db, %s)", error_kind(error))
                return False
            self.states, self.guilds, self.blocked, self.loaded = states, guilds, blocked, True
            self._clear_blocked()
        if bad:
            logger.warning("Capas: %d estados ilegíveis ignorados", bad)
        return True

    def start(self) -> None:
        self._spawn("loop", self._loop())

    def _spawn(self, name: str, coro: Any) -> None:
        task = self._tasks.get(name)
        if self._closed or (task is not None and not task.done()):
            coro.close()
            return
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks[name] = task
        task.add_done_callback(lambda done: self._tasks.pop(name, None) if self._tasks.get(name) is done else None)

    async def close(self) -> None:
        """Para as filas e o coletor (nenhuma tarefa nova depois disto) e grava o uso pendente."""
        self._closed = True
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        await self._flush_usage()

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
                logger.warning("Capas: ciclo do coletor falhou (%s)", error_kind(error))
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
                    logger.warning("Capas: índice do app não carregado (%s)", error_kind(error))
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
        if self._due(sid, state, playlist.url, self._clock()):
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

    def _due(self, sid: str, state: Optional[CoverState], url: str, now: float) -> bool:
        """``needs_fetch``, mais a espera de 1 h depois de uma busca que falhou sem deixar estado (rede ou banco). URL de plataforma
        sem capa (Bandcamp, link curto...) com o "sem capa" já gravado para ela não busca de novo: só uma URL nova."""
        if now - self._retry_at.get(sid, -REFRESH_MIN_S) < REFRESH_MIN_S:
            return False
        uhash = url_hash(url)
        if state is not None and state.cover_key is None and state.url_hash == uhash and classify(url) is None:
            return False
        return needs_fetch(state, uhash, now)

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
            logger.warning("Capas: lista do servidor indisponível (%s)", error_kind(error))
            return
        now = self._clock()
        for playlist in playlists:
            sid = state_id(guild_id, playlist.scope, playlist.name)
            if self._due(sid, self.states.get(sid), playlist.url, now):
                self.schedule(guild_id, playlist)

    async def _fetch_loop(self) -> None:
        while True:
            guild_id, scope, name, url = await self._jobs.get()
            try:
                await self.fetch(guild_id, scope, name, url)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - uma playlist que falha não para a fila
                # sem estado gravado (rede, banco ou defeito): a janela de 1 h vale mesmo assim
                self._retry_at[state_id(guild_id, scope, name)] = self._clock()
                logger.warning("Capas: busca falhou (internal, %s)", error_kind(error))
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
        except OSError, aiohttp.ClientError:  # conexão derrubada e corpo truncado não são ``OSError``
            return None, "network"
        self.png[icon.cover_key] = icon.png
        return icon.cover_key, "ok"

    async def fetch(self, guild_id: int, scope: str, name: str, url: str) -> Optional[str]:
        """Busca, desenha e grava a capa de uma playlist; devolve a ``cover_key`` (ou ``None``: reserva)."""
        now = self._clock()
        sid, uhash = state_id(guild_id, scope, name), url_hash(url)
        if not self.guild_enabled(guild_id) or not self._due(sid, self.states.get(sid), url, now):
            return self.states[sid].cover_key if sid in self.states else None
        key, code = await self.build(url)
        async with self._state_lock:  # o bloqueio do dono e a varredura nunca se intercalam com esta gravação
            if key is not None and key in self.blocked:
                key, code = None, "blocked"
            old = self.states.get(sid)
            state = CoverState(int(guild_id), scope, name_hash(name), uhash, key, now, now)
            await self.store.save_state(sid, state)  # banco primeiro: a memória nunca fica à frente do que foi gravado
            self.states[sid] = state
            self._retry_at.pop(sid, None)
            if key is not None:
                await self._add_ref(key, int(guild_id), now)
        if (old.cover_key if old is not None else None) != key:
            self._touch({int(guild_id)})
        if key is None:
            logger.info("Capas: playlist sem capa (%s)", code)
            return None
        self._enqueue_everywhere(int(guild_id), key)
        return key

    async def _add_ref(self, key: str, guild_id: int, now: float) -> None:
        """Soma o servidor à origem da chave (uma lápide volta a ter uso e mantém o primeiro servidor). Chame com a trava."""
        self._tombstones.pop(key, None)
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
        now = self._clock()
        if code is not None and now - self._deferred_logged.get((key, code), -REFRESH_MIN_S) >= REFRESH_MIN_S:
            self._deferred_logged[(key, code)] = (
                now  # o render repete a recusa a cada opção: uma linha por chave e hora
            )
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
                await self._create_one(app, *item)

    async def _create_one(self, app: AppCoverEmojis, guild_id: int, key: str) -> None:
        """Uma criação da fila; nenhum erro derruba o laço (o log leva só o tipo e o status, I-T10)."""
        try:
            code = await app.create(guild_id, key, self.png_for, self.live_keys, self.creation_refused)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - uma criação que falha não para a fila do app
            logger.warning("Capas: criação falhou (internal, %s)", error_kind(error))
            return
        if code not in ("created", "exists"):
            logger.info("Capas: emoji não criado (%s)", code)
        self._refresh_changed(app)

    async def creation_refused(self, key: str) -> Optional[str]:
        """O motivo para NÃO criar o emoji da chave agora, ou ``None``: bloqueada (na memória ou na lista durável) ou fora das chaves
        em uso. Sem resposta do banco, não cria."""
        if key in self.blocked:
            return "blocked"
        if key not in self.live_keys():
            return "unused"
        try:
            durable = await self.store.is_blocked(key)
        except Exception as error:  # noqa: BLE001 - na dúvida, não sobe
            logger.warning("Capas: lista de bloqueio indisponível (db, %s)", error_kind(error))
            return "db"
        return "blocked" if durable else None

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

    def _live_states(self) -> list[CoverState]:
        """Os estados com chave em uso: não bloqueada, servidor liberado e algum bot do pool nele (o único predicado de "em uso").
        A presença do bot é conferida uma vez por servidor, não por estado."""
        present: dict[int, bool] = {}
        live = []
        for state in self.states.values():
            if state.cover_key is None or state.cover_key in self.blocked or self.guilds.get(state.guild_id) != ALLOWED:
                continue
            if state.guild_id not in present:
                present[state.guild_id] = self._bot_in_guild(state.guild_id)
            if present[state.guild_id]:
                live.append(state)
        return live

    def live_keys(self) -> frozenset[str]:
        """As chaves em uso pela memória. O coletor soma a varredura completa a isto; a criação recusa o que não está aqui."""
        return frozenset(s.cover_key for s in self._live_states() if s.cover_key is not None)

    def _clear_blocked(self) -> None:
        """Defesa em profundidade: todo estado com chave bloqueada perde a chave na memória."""
        if any(s.cover_key in self.blocked for s in self.states.values()):
            self.states = {
                sid: s._replace(cover_key=None) if s.cover_key in self.blocked else s for sid, s in self.states.items()
            }

    # ------------------------------------------------------------------ mensagens persistentes (C6, C13)

    def _visible(self) -> frozenset[tuple[int, str]]:
        return frozenset((s.guild_id, s.cover_key) for s in self._live_states() if s.cover_key is not None)

    def _touch(self, guild_ids: Any) -> None:
        """Redesenha o painel da Jukebox desses servidores (o ``refresh_idle`` agrupa as edições por servidor)."""
        refresh = getattr(getattr(getattr(self.pool, "servers", None), "playlists", None), "refresh_idle", None)
        if refresh is None:
            return
        for gid in sorted(set(guild_ids)):
            try:
                refresh(gid)
            except Exception as error:  # noqa: BLE001 - enfeite: o próximo render corrige
                logger.warning("Capas: painel não atualizado (%s)", error_kind(error))

    def _refresh_changed(self, app: AppCoverEmojis) -> None:
        """Os servidores que usam uma chave cujo emoji entrou ou saiu do índice do app."""
        keys = app.take_changed()
        if keys:
            self._touch(s.guild_id for s in self.states.values() if s.cover_key in keys)

    # ------------------------------------------------------------------ coletor (IC6)

    def _bot_in_guild(self, guild_id: int) -> bool:
        return any(bot.get_guild(guild_id) is not None for bot in self.pool.get_all_bots())

    def _pool_ready(self) -> bool:
        """Pelo menos um bot aberto e todos os abertos prontos: um bot conectando teria o cache de servidores vazio (leitura parcial).
        Um bot fechado de vez (``close``) não segura o coletor para sempre, mas sem nenhum bot aberto nada parece em uso: não coleta."""
        open_bots = [bot for bot in self.pool.get_all_bots() if not bot.is_closed()]
        return bool(open_bots) and all(bot.is_ready() for bot in open_bots)

    async def _server_docs(self, states: dict[str, CoverState]) -> list[dict]:
        """Só os documentos dos servidores que têm estado de capa, e só as playlists deles."""
        gids = sorted({s.guild_id for s in states.values()})
        if not gids:
            return []
        docs = await self.pool.database.query_data(
            db_name=DBModel.servers,
            collection=SERVERS_DB,
            filter={"_id": {"$in": [str(gid) for gid in gids]}},
            projection={"playlists": 1},
        )
        return [dict(doc) for doc in docs]

    async def _scan(self, now: float) -> frozenset[str]:
        """A varredura COMPLETA, inteira sob a trava do serviço: qualquer erro, ou um bot do pool fora do ar, levanta ``ScanFailed``
        (nunca vira "sem referência")."""
        if not self._pool_ready():
            raise ScanFailed("bots")
        async with self._state_lock:
            try:
                states, _bad = await self.store.states()
                guilds = await self.store.guilds()
                blocked = set(await self.store.blocklist())
                docs = await self._server_docs(states)
                refs = await self.store.refs()
            except Exception as error:
                raise ScanFailed(error_kind(error)) from error
            names, unknown = _guild_names(docs)
            orphans = [
                sid
                for sid, s in states.items()
                if s.guild_id not in unknown and (s.scope, s.name_hash) not in names.get(s.guild_id, set())
            ]
            for sid, mine in self.states.items():  # gravado por esta memória e não lido (outro processo apagou): fica
                if sid not in states or mine.fetched_at > states[sid].fetched_at:
                    states[sid] = mine
            before = self._visible()
            self.states = {sid: s for sid, s in states.items() if sid not in orphans}
            self.guilds, self.blocked = guilds, blocked
            self._clear_blocked()
            usage: dict[str, set[int]] = {}
            for s in self._live_states():
                if s.cover_key is not None:
                    usage.setdefault(s.cover_key, set()).add(s.guild_id)
            try:
                await self.store.delete_states(orphans)
                await self._reconcile_refs(refs, usage, now)
            except Exception as error:
                raise ScanFailed(error_kind(error)) from error
            self._touch(gid for gid, _key in before ^ self._visible())  # mudou por outro processo ou pelo dono
        return frozenset(usage)

    async def _reconcile_refs(self, refs: dict[str, RefRecord], usage: dict[str, set[int]], now: float) -> None:
        """``cover_refs`` = quem usa cada chave agora (o primeiro servidor e a data ficam). Sem uso, vira lápide (``guilds`` vazio):
        a origem continua respondendo enquanto o emoji ainda pode existir."""
        for key, guilds in usage.items():
            old = refs.get(key)
            if old is None:
                first = min(guilds)
                await self.store.save_ref(key, RefRecord(frozenset(guilds), first, now, now))
            elif old.guilds != guilds:
                await self.store.save_ref(key, old._replace(guilds=frozenset(guilds), changed_at=now))
        tombstones: dict[str, float] = {}
        for key, old in refs.items():
            if key in usage or key in self.blocked:
                continue
            if old.guilds:
                old = old._replace(guilds=frozenset(), changed_at=now)
                await self.store.save_ref(key, old)
            tombstones[key] = old.changed_at
        self._tombstones = tombstones

    async def _drop_tombstones(self, listed: frozenset[str], now: float) -> None:
        """Apaga a lápide da origem depois que o emoji saiu de TODAS as listagens deste ciclo e passou o prazo. Relê cada uma sob a
        trava: uma busca que voltou a usar a chave nunca perde a origem."""
        due = [k for k, since in self._tombstones.items() if k not in listed and now - since >= REF_TOMBSTONE_S]
        if not due:
            return
        async with self._state_lock:
            try:
                gone = [
                    key
                    for key in due
                    if key not in self.blocked and (rec := await self.store.ref(key)) and not rec.guilds
                ]
                await self.store.delete_refs(gone)
            except Exception as error:  # noqa: BLE001 - fica para o próximo ciclo
                logger.warning("Capas: lápides não apagadas (db, %s)", error_kind(error))
                return
            for key in gone:
                self._tombstones.pop(key, None)

    async def collect(self) -> int:
        """Um ciclo do coletor; devolve quantos ``plc_*`` apagou."""
        now = self._clock()
        if not self.enabled:
            return await self._purge(now)
        try:
            live = await self._scan(now)
        except ScanFailed as error:
            self._scan_failed(str(error))
            return 0
        if self._paused:
            self._paused = False
            logger.info("Capas: coletor retomado (todos os bots do pool prontos)")
        deleted = 0
        listed: Optional[frozenset[str]] = frozenset()
        for app in list(registry().values()):
            if app.bot is None:
                continue
            count, keys = await self._collect_app(app, live, now)
            deleted += count
            listed = None if keys is None or listed is None else listed | keys
            self._refresh_changed(app)
            app.prune()
        if listed is not None:  # só com todas as listagens deste ciclo lidas
            await self._drop_tombstones(listed, now)
            self._unreferenced_since = {k: t for k, t in self._unreferenced_since.items() if k in listed}
        self._prune(now)
        await self._flush_usage()
        if deleted:
            logger.info("Capas: %d emojis órfãos apagados", deleted)
        return deleted

    def _scan_failed(self, reason: str) -> None:
        if reason != "bots":
            logger.warning("Capas: varredura incompleta, nada apagado (scan, %s)", reason)
        elif not self._paused:  # pausa que pode durar: um aviso ao parar, outro ao voltar
            self._paused = True
            logger.warning(
                "Capas: coletor pausado, um bot do pool não está pronto; nada apagado até ele voltar (scan, bots)"
            )

    def _prune(self, now: float) -> None:
        self._rebuilt_at = {k: t for k, t in self._rebuilt_at.items() if now - t < REFRESH_MIN_S}
        self._retry_at = {k: t for k, t in self._retry_at.items() if now - t < REFRESH_MIN_S}
        self._deferred_logged = {k: t for k, t in self._deferred_logged.items() if now - t < REFRESH_MIN_S}

    async def _listing(self, app: AppCoverEmojis) -> Optional[list[Listed]]:
        try:
            return await app.refresh()
        except Exception as error:  # noqa: BLE001 - sem listagem recém-lida, nada é apagado neste app
            logger.warning("Capas: listagem do app falhou (list, %s)", error_kind(error))
            return None

    async def _delete(self, app: AppCoverEmojis, item: Listed) -> bool:
        try:
            await app.bot.http.delete_app_emoji(app.application_id, item.emoji_id)
        except disnake.HTTPException as error:
            logger.warning("Capas: delete falhou (delete, %s)", error_kind(error))
            return False
        app.drop([item.name])
        return True

    async def _collect_app(
        self, app: AppCoverEmojis, live: frozenset[str], now: float
    ) -> tuple[int, Optional[frozenset[str]]]:
        """``(apagados, chaves da listagem recém-lida)``; sem listagem, ``(0, None)``."""
        async with app.lock:
            listing = await self._listing(app)
            if listing is None:
                return 0, None
            for item in listing:
                key = key_of(item.name) or ""
                if key in live:
                    self._unreferenced_since.pop(key, None)
                else:
                    self._unreferenced_since.setdefault(key, now)
            listed = frozenset(item.emoji_id for item in listing)
            deleted = 0
            for item in plan_collection(listing, live, self._unreferenced_since, now, purge=False):
                if not self._pool_ready():
                    break  # um bot caiu no meio: a presença nos servidores deixou de ser confiável
                if not still_deletable(item, live | self.live_keys(), listed, self._clock()):
                    continue  # ganhou referência depois da varredura
                in_use = await self._used_elsewhere(key_of(item.name) or "")
                if in_use is None:
                    break  # sem resposta do banco: nada mais é apagado neste ciclo
                if in_use:
                    continue
                if not await self._delete(app, item):
                    break
                deleted += 1
            return deleted, frozenset(key_of(item.name) or "" for item in listing)

    async def _used_elsewhere(self, key: str) -> Optional[bool]:
        """Releitura da origem durável antes do delete: outro processo no mesmo banco pode ter passado a usar a chave depois da
        varredura (a memória deste processo não vê). ``None`` = banco sem resposta."""
        try:
            record = await self.store.ref(key)
        except Exception as error:  # noqa: BLE001 - na dúvida, não apaga
            logger.warning("Capas: origem não relida, nada mais apagado (db, %s)", error_kind(error))
            return None
        return record is not None and bool(record.guilds) and key not in self.blocked

    async def _purge(self, now: float) -> int:
        """Modo expurgo (chave global desligada): todos os ``plc_*`` de cada app, 50 por ciclo, sem exigir órfão. No primeiro ciclo,
        o painel fixo dos servidores que tinham capa é redesenhado (com a chave desligada, ele volta à reserva)."""
        if self.loaded and not self._purge_redrawn:
            self._purge_redrawn = True
            self._touch(s.guild_id for s in self.states.values() if s.cover_key is not None)
        deleted = 0
        for app in list(registry().values()):
            if app.bot is None or app.application_id in self._purged_clean:
                continue
            async with app.lock:
                listing = await self._listing(app)
                if listing is not None and not listing:
                    self._purged_clean.add(app.application_id)  # nada a expurgar: não lista de novo até reiniciar
                    continue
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
                logger.warning("Capas: uso não gravado (db, %s)", error_kind(error))

    # ------------------------------------------------------------------ comandos do dono (IC4)

    async def block_key(self, key: str, reason: str) -> tuple[int, int]:
        """Bloqueia a capa: lista durável primeiro, depois zera o ``cover_key`` das playlists e apaga o emoji em TODOS os apps.
        Devolve ``(apagados, apps que falharam)``; o erro do banco sobe (o dono precisa saber que não valeu)."""
        now = self._clock()
        async with self._state_lock:  # a varredura nunca desfaz este bloqueio na memória
            record = await self.store.ref(key)
            await self.store.block(key, reason, record.guilds if record else (), now)
            self.blocked.add(key)
            self.png.pop(key, None)
            cleared = {sid: s._replace(cover_key=None) for sid, s in self.states.items() if s.cover_key == key}
            touched = {s.guild_id for s in cleared.values()} | set(record.guilds if record else ())
            self.states = {**self.states, **cleared}
            for sid, state in cleared.items():
                try:  # a lista durável já vale para todos; o estado gravado é só arrumação
                    await self.store.save_state(sid, state)
                except Exception as error:  # noqa: BLE001 - o bloqueio já está gravado
                    logger.warning("Capas: estado não zerado no banco (db, %s)", error_kind(error))
        deleted, failed = await self._delete_everywhere(key)  # fora da trava do serviço: só a app.lock de cada app
        self._touch(touched)
        return deleted, failed

    async def _delete_everywhere(self, key: str) -> tuple[int, int]:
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
            self._refresh_changed(app)
        return deleted, failed

    async def unblock_key(self, key: str) -> bool:
        async with self._state_lock:
            removed = await self.store.unblock(key)
            self.blocked.discard(key)
        return bool(removed)

    async def set_guild(self, guild_id: int, status: Optional[str]) -> None:
        """``allowed``, ``blocked`` ou ``None`` (sai da lista). Bloquear ou tirar faz as playlists caírem na reserva já; o coletor limpa."""
        async with self._state_lock:  # a varredura nunca desfaz esta mudança na memória
            if status is None:
                await self.store.remove_guild(guild_id)
                self.guilds.pop(int(guild_id), None)
            else:
                await self.store.set_guild(guild_id, status, self._clock())
                self.guilds[int(guild_id)] = status
        self._touch({int(guild_id)})

    async def forget_guild(self, guild_id: int) -> None:
        """Os dados do servidor saem do banco e da memória (a retenção dos servidores sem bots)."""
        async with self._state_lock:  # a varredura nunca traz de volta um estado que só esta memória tem
            await self.store.forget_guild(guild_id, self._clock())
            self.states = {sid: s for sid, s in self.states.items() if s.guild_id != guild_id}
            if self.guilds.get(guild_id) != BLOCKED:
                self.guilds.pop(guild_id, None)

    def warn_limited(self, where: str, error: BaseException) -> None:
        """Um aviso por lugar a cada ``WARN_EVERY_S`` (um defeito persistente no render sairia uma vez por opção de cada select)."""
        now = self._clock()
        if now - self._warned_at.get(where, -WARN_EVERY_S) >= WARN_EVERY_S:
            self._warned_at[where] = now
            logger.warning("Capas: %s falhou (internal, %s)", where, error_kind(error))

    async def origin(self, key: str) -> Optional[RefRecord]:
        return await self.store.ref(key)


def playlist_emoji(bot: Any, guild_id: Optional[int], playlist: Playlist, platform_emoji: str) -> str:
    """O emoji da opção de playlist no select (S1 a S4). Sem o serviço: ``icon`` > plataforma, como antes."""
    service = getattr(getattr(bot, "pool", None), "playlist_covers", None)
    if not isinstance(service, PlaylistCoverService):
        return playlist.icon or platform_emoji
    try:
        return service.resolve(bot, guild_id, playlist, platform_emoji)
    except Exception as error:  # noqa: BLE001 - um defeito no caminho da capa nunca derruba os selects (S1 a S4)
        service.warn_limited("resolvedor", error)
        return playlist.icon or platform_emoji
