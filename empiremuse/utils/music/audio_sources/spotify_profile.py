"""As playlists públicas de um perfil do Spotify, lidas da página pública dele, sem login. O ÚNICO lugar que abre essa página.

A página não é uma API: pode mudar ou sumir sem aviso. Por isso toda leitura termina em uma de três respostas (``Status``), nunca em erro:
``listed`` (até ``MAX_PLAYLISTS``, as que a página mostra), ``empty`` (a página veio sem nenhuma) e ``unavailable`` (o resto).

Saída: host fixo, o id como um segmento codificado, e o núcleo do ``CoverFetcher`` (IP público fixado, sem proxy, cookie, compressão nem
redirecionamento, 5 s), só ``text/html`` até 1 MiB. Um pedido por vez e 20 por minuto no processo, e de cada pessoa um por vez e 4
por minuto (o que sai do cache não conta); um 429 para tudo pelo ``Retry-After``.
Leitura: só a entrada do perfil pedido; cada playlist entra pelo id conferido, e o link é montado por nós. O log leva só o motivo, nunca o id.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Any, NamedTuple, Optional

import yarl
from aiohttp import ClientError
from cachetools import TTLCache

from empiremuse.rules.cover import MIB, HostRule, host_allowed, parse_cover_hosts
from empiremuse.rules.ratelimit import retry_after_seconds
from empiremuse.rules.spotify_links import OPEN_HOST, PLAYLIST, USER, SpotifyLink, valid_user_id
from empiremuse.rules.text import clean_track_name
from empiremuse.utils.music.audio_sources.spotify import PUBLIC_USER_AGENT
from empiremuse.utils.music.cover_fetch import CoverError, CoverFetcher, cover_url

logger = logging.getLogger(__name__)

PAGE_MAX_BYTES = MIB
MAX_PLAYLISTS = 10
NAME_MAX = 100
CACHE_TTL_S = 600
FAILURE_TTL_S = 60
CACHE_ENTRIES = 256
PER_MINUTE = 20
PER_PERSON = 4  # destes, quantos podem ser da mesma pessoa
WINDOW_S = 60
QUEUE_WAIT_S = 10.0  # quanto alguém espera a vez (um pedido por vez)

_STATE = re.compile(rb'<script\b[^>]{0,200}\bid="initialState"[^>]{0,200}>([^<]*)</script>')
_PLAYLIST_URI = re.compile(r"spotify:playlist:([A-Za-z0-9]{22})")

Fetch = Callable[[yarl.URL], Awaitable[bytes]]


class Status(StrEnum):
    LISTED = "listed"
    EMPTY = "empty"
    UNAVAILABLE = "unavailable"


# O texto de cada resposta sem lista: diz que ela não veio e oferece colar o link de uma playlist pública.
MESSAGE_KEYS = {Status.EMPTY: "spotify.profile.empty", Status.UNAVAILABLE: "spotify.profile.unavailable"}


class ProfilePlaylist(NamedTuple):
    id: str
    name: str
    cover_url: Optional[str] = None

    @property
    def url(self) -> str:
        return SpotifyLink(PLAYLIST, self.id).url


class Profile(NamedTuple):
    status: Status
    name: str = ""
    avatar: Optional[str] = None
    playlists: tuple[ProfilePlaylist, ...] = ()


UNAVAILABLE = Profile(Status.UNAVAILABLE)


def _at(value: Any, *path: str) -> Any:
    """O valor aninhado, ou ``None`` se algum nível não é um objeto."""
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def _image(sources: Any, hosts: HostRule) -> Optional[str]:
    """A última imagem (a maior) de um host da lista de capas."""
    for source in reversed(sources if isinstance(sources, list) else []):
        url = cover_url(_at(source, "url"))
        if url is not None and host_allowed(hosts, url.raw_host or ""):
            return str(url)
    return None


def _playlist(item: Any, hosts: HostRule) -> Optional[ProfilePlaylist]:
    data = _at(item, "data")
    uri = _at(data, "uri")
    match = _PLAYLIST_URI.fullmatch(uri) if isinstance(uri, str) else None
    name = clean_track_name(_at(data, "name"), 1, NAME_MAX)
    if match is None or name is None:
        return None
    images = _at(data, "images", "items")
    first = images[0] if isinstance(images, list) and images else None
    return ProfilePlaylist(match[1], name, _image(_at(first, "sources"), hosts))


def parse_page(body: bytes, user_id: str, hosts: HostRule) -> Profile:
    """``listed`` ou ``empty``; ``CoverError("page")`` se a página não tem o formato esperado."""
    match = _STATE.search(body)
    if match is None:
        raise CoverError("page")
    try:
        state = json.loads(base64.b64decode(match[1].strip(), validate=True))
    except (ValueError, RecursionError) as error:
        raise CoverError("page") from error
    entry = _at(state, "entities", "items", f"spotify:user:{user_id}")
    items = _at(entry, "publicPlaylistsV2", "items")
    if not isinstance(items, list):
        raise CoverError("page")
    found: dict[str, ProfilePlaylist] = {}
    for item in items:  # as primeiras ``MAX_PLAYLISTS`` válidas e diferentes
        if (playlist := _playlist(item, hosts)) is not None:
            found.setdefault(playlist.id, playlist)
            if len(found) == MAX_PLAYLISTS:
                break
    if items and not found:
        raise CoverError("page")
    return Profile(
        Status.LISTED if found else Status.EMPTY,
        clean_track_name(_at(entry, "name"), 1, NAME_MAX) or user_id,
        _image(_at(entry, "avatar", "sources"), hosts),
        tuple(found.values()),
    )


class SpotifyProfileReader:
    """``fetch`` e ``clock`` são trocados nos testes."""

    def __init__(
        self, hosts: HostRule, *, fetch: Optional[Fetch] = None, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._hosts, self._clock = hosts, clock
        self._fetch: Fetch = fetch or CoverFetcher(
            HostRule(False, frozenset({OPEN_HOST}), frozenset()),
            max_bytes=PAGE_MAX_BYTES,
            accept="text/html",
            content_types=frozenset({"text/html"}),
            user_agent=PUBLIC_USER_AGENT,
        )
        self._read: TTLCache[str, Profile] = TTLCache(CACHE_ENTRIES, CACHE_TTL_S, timer=clock)
        self._failed: TTLCache[str, Profile] = TTLCache(CACHE_ENTRIES, FAILURE_TTL_S, timer=clock)
        self._turn = asyncio.Lock()
        # quando e de quem: os últimos ``PER_MINUTE`` pedidos bastam aos dois limites
        self._started: deque[tuple[float, int]] = deque(maxlen=PER_MINUTE)
        self._reading: set[int] = set()
        self._paused_until = 0.0

    def _known(self, user_id: str) -> Optional[Profile]:
        return self._read.get(user_id) or self._failed.get(user_id)

    def _over_the_limit(self, person: int) -> bool:
        now = self._clock()
        return sum(who == person and now - at < WINDOW_S for at, who in self._started) >= PER_PERSON

    async def read(self, user_id: str, person: int) -> Profile:
        """O perfil ``user_id``, pedido por ``person`` (o id no Discord de quem pediu)."""
        if not valid_user_id(user_id):
            return self._unavailable("id")
        if (known := self._known(user_id)) is not None:
            return known
        if person in self._reading or self._over_the_limit(person):
            return self._unavailable("person")
        self._reading.add(person)
        try:
            return await self._in_turn(user_id, person)
        finally:
            self._reading.discard(person)

    async def _in_turn(self, user_id: str, person: int) -> Profile:
        try:
            async with asyncio.timeout(QUEUE_WAIT_S):
                await self._turn.acquire()
        except TimeoutError:
            return self._unavailable("busy")
        try:
            # quem esperou pode já ter a resposta de outro pedido
            return self._known(user_id) or await self._request(user_id, person)
        finally:
            self._turn.release()

    async def _request(self, user_id: str, person: int) -> Profile:
        now = self._clock()
        if now < self._paused_until:
            return self._unavailable("paused")
        if len(self._started) == PER_MINUTE and now - self._started[0][0] < WINDOW_S:
            return self._unavailable("rate")
        self._started.append((now, person))
        try:
            body = await self._fetch(yarl.URL(SpotifyLink(USER, user_id).url, encoded=True))
            profile = await asyncio.to_thread(parse_page, body, user_id, self._hosts)
        except CoverError as error:
            if error.status == 429:
                self._paused_until = self._clock() + retry_after_seconds(error.retry_after)
            reason = error.code if error.status is None else f"{error.code} {error.status}"
        except (ClientError, OSError) as error:  # ``TimeoutError`` é um ``OSError``
            reason = type(error).__name__
        else:
            self._read[user_id] = profile
            return profile
        finally:
            # o pedido conta a partir de quando terminou, depois de ter saído (um por vez: é o último registrado)
            self._started[-1] = (self._clock(), person)
        self._failed[user_id] = UNAVAILABLE
        return self._unavailable(reason)

    @staticmethod
    def _unavailable(reason: str) -> Profile:
        logger.warning("Spotify: lista do perfil público não obtida (%s).", reason)
        return UNAVAILABLE


_READER: Optional[SpotifyProfileReader] = None


def profile_reader(cover_hosts: object) -> SpotifyProfileReader:
    """A instância do processo (dona única do cache e do limite de pedidos), criada no primeiro uso com o ``COVER_HOSTS`` já validado pelo
    ``config_loader``."""
    global _READER
    if _READER is None:
        _READER = SpotifyProfileReader(parse_cover_hosts(cover_hosts))
    return _READER
