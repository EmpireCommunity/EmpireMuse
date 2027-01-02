"""A busca de músicas e o "adicionar por URL" do painel e da Activity (contrato do player, I4).

A busca é só texto e vai sempre com o prefixo de um motor ligado num nó que atende a call. O link passa por ``rules/player_links`` e pelo
filtro de IP antes do nó; o de um atalho, de novo, depois de aberto uma vez. O que sai é a ficha da música com um ``ref`` de quem buscou; a
faixa fica no servidor. O texto buscado, o link e a mensagem de erro do nó nunca vão ao log: só o tipo da falha.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import sys
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Sequence
from functools import partial
from typing import Any, NamedTuple, Optional, Union
from urllib.parse import urlsplit

import aiohttp

from empiremuse import wavelink
from empiremuse.player.bring import join_refusal
from empiremuse.player.call import Call, look, resolve_call, voice_channel, voice_guild
from empiremuse.player.refs import REFS_PER_USER, RefStore
from empiremuse.player.results import Actor, Refused
from empiremuse.player.seats import Seats
from empiremuse.player.snapshot import cover_to_save, found_item, plain, song_url
from empiremuse.rules.cover import HostRule
from empiremuse.rules.node_links import DEEZER, SPOTIFY
from empiremuse.rules.player_links import DESTINATION_MAX, SHORT_HOSTS, PlayerLink, read_player_link, short_player_link
from empiremuse.rules.search_engines import SEARCH_PROVIDERS, active_engines
from empiremuse.rules.spotify_links import song_link
from empiremuse.utils.music.cover_fetch import CoverError, CoverFetcher, cover_url
from empiremuse.utils.music.errors import GenericError
from empiremuse.utils.music.models import LavalinkPlaylist, LavalinkTrack
from empiremuse.utils.track_blocklist import blocklist_of
from empiremuse.utils.url_guard import SAVED_LINK_THREADS, UnsafeUrl, ensure_public_url, log_refusal, saved_link_lookup

logger = logging.getLogger(__name__)

SEARCH_WAIT_S = 8.0
RESOLVE_WAIT_S = 15.0  # uma playlist grande demora mais que uma busca
REQUEST_MAX_S = 30.0  # o nó não sabe que ninguém espera mais: o pedido segura a vaga até terminar, no máximo isto
SEARCHES, SEARCHES_PER_CALL = 4, 2
RESULTS_PER_ENGINE = 10
# a conferência dos links que vêm do banco: o prazo a partir da primeira vaga do pedido e, antes, o da espera por ela. O painel espera 20 s, e
# depois dela ainda vêm a trava da fila e a entrada na call
LINKS_WAIT_S, LINKS_TURN_WAIT_S = 8.0, 6.0

OK, FAILED, TIMEOUT = "ok", "failed", "timeout"


class Found(NamedTuple):
    """O que um link abriu: uma faixa (``name`` é ``None``) ou uma lista."""

    name: Optional[str]
    tracks: list[Any]


Answer = Union[dict[str, Any], Refused]
Running = list[asyncio.Task[Any]]  # os pedidos ao nó feitos com a vaga
Job = Callable[[Running], Awaitable[Answer]]
Location = Callable[[str], Awaitable[Optional[str]]]
Guard = Callable[..., Awaitable[None]]
Lookup = Callable[[str, int], asyncio.Future[list[str]]]


class PublicDNS:
    """Só para exibir as mais tocadas. Cada leitura ainda passa pelo filtro de IP."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._sites: OrderedDict[tuple[str, int], tuple[float, tuple[str, ...]]] = OrderedDict()

    def get(self, key: tuple[str, int]) -> list[str] | None:
        if (entry := self._sites.get(key)) is None:
            return None
        expires, addresses = entry
        if self._clock() >= expires:
            del self._sites[key]
            return None
        self._sites.move_to_end(key)
        return list(addresses)

    def keep(self, key: tuple[str, int], addresses: list[str]) -> None:
        self._sites[key] = self._clock() + 60.0, tuple(addresses)
        self._sites.move_to_end(key)
        if len(self._sites) > 128:
            self._sites.popitem(last=False)


class Spot(NamedTuple):
    """De onde a pessoa busca: o bot que atende a call dela, e a call."""

    bot: Any
    guild_id: int
    channel_id: Optional[int]


async def short_link_target(short: str) -> Optional[str]:
    """Para onde o atalho aponta (texto de fora: quem chama confere), num pedido só, com o endereço conferido e fixado."""
    if (url := cover_url(short)) is None:
        return None
    try:
        return await CoverFetcher(HostRule(False, SHORT_HOSTS, frozenset())).location(url)
    except (CoverError, aiohttp.ClientError, OSError) as error:
        logger.warning("Link curto não aberto (%s).", getattr(error, "code", type(error).__name__))
        return None


def _nodes(bot: Any) -> list[Any]:
    """Os nós de áudio do bot que respondem agora, o menos ocupado primeiro."""
    ready = [node for node in bot.music.nodes.values() if node.is_available and node.available]
    return sorted(ready, key=lambda node: len(node.players))


class PlayerSearch:
    def __init__(
        self,
        pool: Any,
        refs: RefStore,
        *,
        search_wait_s: float = SEARCH_WAIT_S,
        resolve_wait_s: float = RESOLVE_WAIT_S,
        links_wait_s: float = LINKS_WAIT_S,
        location: Location = short_link_target,
        guard: Guard = ensure_public_url,
        saved_lookup: Lookup = saved_link_lookup,
    ) -> None:
        self._pool, self._refs = pool, refs
        self._search_wait_s, self._resolve_wait_s = search_wait_s, resolve_wait_s
        self._location, self._guard = location, guard
        self._links_wait_s, self._saved_lookup = links_wait_s, saved_lookup
        # uma vaga por thread do DNS e uma por pessoa: a playlist grande de uma não deixa a de outra sem conferência
        self._link_seats = Seats(SAVED_LINK_THREADS, 1, turns=True)
        self._seats = Seats(SEARCHES, SEARCHES_PER_CALL)
        self._own_seats = Seats(sys.maxsize, 1)  # uma vaga por pessoa em cada call: ninguém toma as duas
        self._jobs: dict[int, asyncio.Task[Answer]] = {}

    # ------------------------------------------------------------------ o que a call pode buscar

    def _spot(self, actor: Actor) -> Spot | Refused:
        """O bot que toca na call da pessoa ou, sem player, o que entraria nela."""
        from empiremuse.utils.music.checks import pick_request_bot

        call = resolve_call(self._pool, actor.user_id, actor.guild_id)
        if isinstance(call, Call):
            return Spot(call.bot, call.guild_id, call.channel_id)
        if call not in ("no_player", "not_in_voice"):
            return Refused(call)
        guild_id = actor.guild_id if actor.guild_id is not None else voice_guild(self._pool, actor.user_id)
        seen = [bot for bot in self._pool.get_all_bots() if bot.user and guild_id is not None]
        seen = [bot for bot in seen if voice_channel(bot, guild_id, actor.user_id) is not None]
        if guild_id is None or not seen:
            return Refused("not_in_voice")
        if not (alive := [bot for bot in seen if bot.gateway_up(guild_id)]):
            return Refused("bot_unavailable")
        bot = pick_request_bot(self._pool, guild_id, alive[0].get_guild(guild_id).get_member(actor.user_id))
        if bot is None:
            return Refused("no_free_bot")
        return Spot(bot, guild_id, voice_channel(alive[0], guild_id, actor.user_id).id)

    def queueing(self, actor: Actor) -> dict[str, Any]:
        """Para quem não vê um player: pôr uma música na fila traria o bot agora? É uma prévia; quem decide é o ``enqueue``."""
        call = resolve_call(self._pool, actor.user_id, actor.guild_id)
        found: Any = self._spot(actor) if isinstance(call, str) else look(call, actor.user_id)
        if isinstance(found, Spot):  # o que depende da configuração do servidor, que exige esperar, só o pedido confere
            guild = found.bot.get_guild(found.guild_id)
            voice = voice_channel(found.bot, found.guild_id, actor.user_id)
            player = found.bot.music.players.get(found.guild_id)
            if voice is None:
                found = Refused("no_free_bot")
            elif player is not None and player.is_connected:  # perdeu a call: ``bring_player`` não o reconecta
                found = Refused("no_player")
            else:
                found = join_refusal(found.bot, guild, voice, {"check_other_bots_in_vc": False})
        refusal = found.code if isinstance(found, Refused) else found if isinstance(found, str) else None
        return {"can_queue": refusal is None, "queue_refusal": refusal}

    def engines(self, actor: Actor) -> list[str] | Refused:
        spot = self._spot(actor)
        if isinstance(spot, Refused):
            return spot
        return active_engines(node.search_providers for node in _nodes(spot.bot))

    # ------------------------------------------------------------------ busca por texto

    async def search(self, actor: Actor, text: str, engines: Sequence[str]) -> Answer:
        """As músicas de cada motor, todos ao mesmo tempo; a falha ou a demora de um não tira o resultado dos outros."""
        spot = self._spot(actor)
        if isinstance(spot, Refused):
            return spot
        nodes = _nodes(spot.bot)
        chosen = [
            next((n for n in nodes if SEARCH_PROVIDERS.get(engine) in n.search_providers), None) for engine in engines
        ]
        if None in chosen:
            return Refused("engine_unavailable")
        deadline = asyncio.get_running_loop().time() + self._search_wait_s

        async def job(running: Running) -> Answer:
            tasks = [
                asyncio.create_task(self._engine(node, f"{SEARCH_PROVIDERS[engine]}:{text}", actor.user_id, running))
                for engine, node in zip(engines, chosen, strict=True)
            ]
            try:
                await asyncio.wait(tasks, timeout=max(0.0, deadline - asyncio.get_running_loop().time()))
                found = [task.result() if task.done() else (TIMEOUT, []) for task in tasks]
            finally:
                for task in tasks:
                    task.cancel()
            return {
                "results": [
                    {"engine": engine, "status": status, "items": self._items(actor.user_id, tracks)}
                    for engine, (status, tracks) in zip(engines, found, strict=True)
                ]
            }

        return await self._run(actor.user_id, spot, deadline, job)

    async def _engine(self, node: Any, query: str, user_id: int, running: Running) -> tuple[str, list[Any]]:
        try:
            found = await self._request(self._ask(node, query, user_id), running)
        except wavelink.TrackNotFound:
            return OK, []
        except Exception as error:  # noqa: BLE001 - um motor que falha não derruba os outros
            logger.warning("Busca do player falhou num motor (%s).", type(error).__name__)
            return FAILED, []
        if found is None:
            return FAILED, []
        return OK, self._allowed(getattr(found, "tracks", found))[:RESULTS_PER_ENGINE]

    def _allowed(self, tracks: Iterable[Any]) -> list[Any]:
        return blocklist_of(self._pool).only_allowed(list(tracks))

    @staticmethod
    async def _request(asking: Coroutine[Any, Any, Any], running: Running) -> Any:
        """Quem espera pode desistir; o pedido segue, porque cancelar a espera não para o trabalho do nó."""

        async def limited() -> Any:
            async with asyncio.timeout(REQUEST_MAX_S):
                return await asking

        task = asyncio.get_running_loop().create_task(limited())
        task.add_done_callback(
            lambda done: done.cancelled() or done.exception()
        )  # a falha que ninguém viu não vai ao log
        running.append(task)
        await asyncio.wait({task})
        return task.result()

    @staticmethod
    async def _ask(node: Any, query: str, user_id: int) -> Any:
        return await node.get_tracks(
            query,
            track_cls=LavalinkTrack,
            playlist_cls=LavalinkPlaylist,
            requester=user_id,
            retry_on_failure=False,  # uma falha não vira mais pedidos ao mesmo site
        )

    # ------------------------------------------------------------------ por link

    async def resolve(self, actor: Actor, url: str) -> Answer:
        """A faixa, a lista ou, no vídeo aberto dentro de uma playlist, os dois links para a pessoa escolher."""
        return await self._open(actor, url, partial(self._shown, actor.user_id))

    async def open_saved(self, actor: Actor, url: str) -> Answer:
        """O link de uma playlist do servidor, que a tela não vê: como ``resolve``, sem perguntar entre o vídeo e a playlist, porque a
        pergunta levaria o link. As músicas saem sem a playlist, porque a pessoa pode pedi-las na call de outro servidor."""
        return await self._open(actor, url, partial(self._shown, actor.user_id, saved=True), want_list=True)

    def _shown(self, user_id: int, found: Found, *, saved: bool = False) -> Answer:
        """``saved``: o link é do servidor e não sai, nem pelas músicas."""
        tracks = found.tracks[: 1 if found.name is None else REFS_PER_USER]
        items = self._items(user_id, [_alone(track) for track in tracks] if saved else tracks)
        if found.name is None:
            return {"kind": "track", "item": {**items[0], "url": None} if saved else items[0]}
        return {"kind": "list", "name": found.name, "total": len(found.tracks), "items": items}

    async def open_list(self, actor: Actor, url: str) -> Found | Refused:
        """A lista inteira de um link, para guardar: pelas mesmas regras e vagas de ``resolve``, sem ``ref``. No vídeo aberto dentro de uma
        playlist é a playlist; uma faixa só é recusada."""
        opened: list[Found] = []

        def keep(found: Found) -> Answer:
            if found.name is None:
                return Refused("url_refused", {"reason": "not_a_list"})
            opened.append(found)
            return {}

        answer = await self._open(actor, url, keep, want_list=True)
        return answer if isinstance(answer, Refused) else opened[0]

    async def unsafe_links(
        self, user_id: int, urls: Iterable[str], cache: PublicDNS | None = None
    ) -> frozenset[str] | Refused:
        """Destes links, já lidos por ``rules/player_links``, os que o filtro de IP recusa e os que ele não conferiu a tempo. ``busy``: o prazo
        acabou sem nenhum aceito, e recusar os links seria dizer que são ruins sem ter olhado.

        Uma consulta de DNS por site, um site por vez por pessoa (o Bandcamp tem um por artista). O de mais músicas vai primeiro."""
        by_host: dict[str, list[str]] = {}
        for url in urls:
            by_host.setdefault(urlsplit(url).netloc, []).append(url)
        bad, started, late = dict(by_host), False, False
        try:
            async with asyncio.timeout(LINKS_TURN_WAIT_S) as limit:
                for host, group in sorted(by_host.items(), key=lambda site: -len(site[1])):
                    looking: list[asyncio.Future[Any]] = []
                    async with self._link_seats.hold(user_id, looking):
                        if not started:  # o prazo da conferência não corre enquanto a pessoa espera a vez
                            started = True
                            limit.reschedule(asyncio.get_running_loop().time() + self._links_wait_s)
                        if await self._safe_site(group[0], looking, cache):
                            del bad[host]
                        elif not all(asked.done() for asked in looking):  # o filtro desistiu antes de o DNS responder
                            late = True
        except TimeoutError:
            late = True
        if bad:  # só a conta: o site é o artista, e a playlist é particular
            logger.warning(
                "Links guardados: %d de %d sites recusados ou não conferidos a tempo", len(bad), len(by_host)
            )
        if late and len(bad) == len(by_host):
            return Refused("busy", {"reason": "timeout"})
        return frozenset(url for group in bad.values() for url in group)

    async def _safe_site(self, url: str, looking: list[asyncio.Future[Any]], cache: PublicDNS | None) -> bool:
        """``looking`` recebe a consulta: a vaga só volta quando a thread dela termina, mesmo que o filtro já tenha desistido."""

        fresh: tuple[tuple[str, int], list[str]] | None = None

        async def resolve(host: str, port: int) -> list[str]:
            nonlocal fresh
            key = (host, port)
            if cache is not None and (addresses := cache.get(key)) is not None:
                return addresses
            looking.append(asked := self._saved_lookup(host, port))
            await asyncio.wait({asked})  # não cancela a consulta: a thread não para no meio
            fresh = key, asked.result()
            return fresh[1]

        try:
            await self._guard(url, resolve=resolve)
        except UnsafeUrl:
            return False
        if cache is not None and fresh is not None:
            cache.keep(*fresh)
        return True

    async def _open(
        self, actor: Actor, url: str, show: Callable[[Found], Answer], *, want_list: bool = False
    ) -> Answer:
        """Abre o link e responde por ``show``. ``want_list``: entre o vídeo e a playlist dele, a playlist, sem perguntar."""
        link, short = read_player_link(url), short_player_link(url)
        if link is None and short is None:
            return Refused("url_refused")
        spot = self._spot(actor)
        if isinstance(spot, Refused):
            return spot
        if link is not None and link.playlist_url:
            if not want_list:
                return _choice(link)
            link = PlayerLink(link.source, link.playlist_url)

        deadline = asyncio.get_running_loop().time() + self._resolve_wait_s

        async def job(running: Running) -> Answer:
            try:
                async with asyncio.timeout_at(deadline):
                    return await follow(running)
            except TimeoutError:
                return Refused("node_unavailable", {"reason": "timeout"})

        async def follow(running: Running) -> Answer:
            target = link
            if target is None and short is not None:
                if (location := await self._location(short)) is None:
                    return Refused("no_results")
                if (
                    target := read_player_link(location, DESTINATION_MAX)
                ) is None:  # um salto só: outro atalho também é recusado
                    return Refused("url_refused")
                if target.playlist_url:
                    if not want_list:
                        return _choice(target)
                    target = PlayerLink(target.source, target.playlist_url)
            assert target is not None
            found = await self._load(spot.bot, target, actor.user_id, running)
            return found if isinstance(found, Refused) else show(found)

        return await self._run(actor.user_id, spot, deadline, job)

    async def _load(self, bot: Any, link: PlayerLink, user_id: int, running: Running) -> Found | Refused:
        nodes = [node for node in _nodes(bot) if link.source in node.info.get("sourceManagers", ())]
        client = {SPOTIFY: self._from_spotify, DEEZER: self._from_deezer}.get(link.source)
        if not nodes and client is None:
            return Refused("engine_unavailable" if _nodes(bot) else "node_unavailable")
        try:
            await self._guard(link.url)
        except UnsafeUrl as error:
            log_refusal(error)
            return Refused("url_refused")
        try:
            asking = self._ask(nodes[0], link.url, user_id) if nodes else client(bot, link.url, user_id)  # type: ignore[misc]
            found = await self._request(asking, running)
        except (wavelink.TrackNotFound, wavelink.TrackLoadError, GenericError) as error:
            logger.info("Link do player sem resultado (%s).", type(error).__name__)
            return Refused("no_results")
        except Exception as error:  # noqa: BLE001 - a mensagem do nó pode trazer o link: só o tipo vai ao log
            logger.warning("Link do player não carregado (%s).", type(error).__name__)
            return Refused("node_unavailable")
        if found is None and nodes:  # o nó respondeu com erro HTTP: o link pode estar certo
            return Refused("node_unavailable")
        tracks = list(getattr(found, "tracks", found or ()))
        if not tracks:
            return Refused("no_results")
        if not (tracks := self._allowed(tracks)):
            return Refused("no_results", {"reason": "unavailable"})
        return Found(plain(found.name) if hasattr(found, "tracks") else None, tracks)

    async def _from_spotify(self, bot: Any, url: str, user_id: int) -> Any:
        client = self._pool.spotify
        return await client.get_tracks(bot, user_id, url, search=False) if client else None

    async def _from_deezer(self, bot: Any, url: str, user_id: int) -> Any:
        client = self._pool.deezer
        return await client.get_tracks(user_id, url, search=False) if client else None

    # ------------------------------------------------------------------ vagas e fichas

    async def _run(self, user_id: int, spot: Spot, deadline: float, job: Job) -> Answer:
        """Faz o pedido numa vaga, esperada até o prazo. Um pedido novo da mesma pessoa cancela o anterior dela."""

        async def seated() -> Answer:
            call, running = (spot.guild_id, spot.channel_id), []
            try:
                async with (
                    asyncio.timeout_at(deadline) as wait,
                    self._own_seats.hold((*call, user_id), running),
                    self._seats.hold(call, running),
                ):
                    wait.reschedule(None)  # com a vaga na mão, o prazo que resta é do pedido
                    return await job(running)
            except TimeoutError:
                return Refused("busy", {"reason": "timeout"})

        if (previous := self._jobs.get(user_id)) is not None:
            previous.cancel()
        task = self._jobs[user_id] = asyncio.get_running_loop().create_task(seated())
        try:
            await asyncio.wait({task})
        finally:
            task.cancel()  # sem efeito se já acabou; quem pediu foi embora: a vaga volta com o último pedido ao nó
            if self._jobs.get(user_id) is task:
                del self._jobs[user_id]
        return Refused("busy", {"reason": "replaced"}) if task.cancelled() else task.result()

    def _items(self, user_id: int, tracks: Sequence[Any]) -> list[dict[str, Any]]:
        refs = self._refs.keep(user_id, tracks)
        return [found_item(track, ref) for track, ref in zip(tracks, refs, strict=True)]

    def forget_user(self, user_id: int) -> None:
        """O apagamento de dados: para o pedido em curso e descarta as músicas achadas."""
        if (job := self._jobs.get(user_id)) is not None:
            job.cancel()
        self._refs.forget_user(user_id)

    def forget_all(self) -> None:
        for job in self._jobs.values():
            job.cancel()
        self._refs.forget_all()


def _alone(track: Any) -> Any:
    """Uma cópia da música sem a playlist por onde foi aberta, nem no link dela."""
    mine = copy.copy(track)
    mine.info = {**track.info, "uri": song_url(track.uri) or track.uri}
    if song_link(track.uri) is not None and cover_to_save(track) is None:
        mine.info["artworkUrl"] = ""  # a imagem é a da playlist, e sem ela junto passaria pela da música
    mine.playlist = None
    return mine


def _choice(link: PlayerLink) -> dict[str, Any]:
    return {"kind": "choice_required", "track": link.url, "playlist": link.playlist_url}
