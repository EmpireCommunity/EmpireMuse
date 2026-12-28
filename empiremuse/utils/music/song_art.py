"""A capa de uma música do Spotify que chegou sem a dela: a página pública de uma playlist só traz a imagem da playlist (T-1240).

Pergunta ao oEmbed público, sem chave, pelo id já conferido (``rules/spotify_links``), no núcleo do ``CoverFetcher`` (host fixo, IP público
fixado, sem redirecionamento, 64 KiB, 5 s). Só a capa de um álbum serve de resposta. Uma pergunta por música, dividida por quem a espera; o
que foi achado e o que falhou ficam em memória, com teto. Um 429 para as perguntas pelo tempo que o Spotify pede. Nunca levanta, e o log leva
só o código.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any, Optional

import aiohttp
import yarl
from cachetools import LRUCache, TTLCache

from empiremuse.rules.cover import COVER_FAILURE_ENTRIES, COVER_FAILURE_TTL_S, COVER_TOTAL_TIMEOUT_S, HostRule
from empiremuse.rules.playlist_cover import META_CONTENT_TYPES, META_MAX_BYTES
from empiremuse.rules.ratelimit import retry_after_seconds
from empiremuse.rules.spotify_links import OPEN_HOST, SpotifyLink, is_song_art, song_link
from empiremuse.utils.music.cover_fetch import CoverError, CoverFetcher
from empiremuse.utils.music.covers import Fetch
from empiremuse.utils.music.playlist_cover_source import read_field

logger = logging.getLogger(__name__)

KNOWN_MAX = 4096
MESSAGE_WAIT_S = 1.5  # quanto a mensagem do Discord espera pela capa da música que começou
TOO_MANY = 429


class SongArt:
    def __init__(self, *, fetch: Optional[Fetch] = None, clock: Callable[[], float] = time.monotonic) -> None:
        self._fetch: Fetch = fetch or CoverFetcher(
            HostRule(False, frozenset({OPEN_HOST}), frozenset()),
            max_bytes=META_MAX_BYTES,
            accept="application/json",
            content_types=META_CONTENT_TYPES,
        )
        self._clock, self._paused_until = clock, float("-inf")
        self._known: LRUCache[str, str] = LRUCache(KNOWN_MAX)
        self._misses: TTLCache[str, bool] = TTLCache(COVER_FAILURE_ENTRIES, COVER_FAILURE_TTL_S, timer=clock)
        self._flights: dict[str, asyncio.Task[Optional[str]]] = {}

    async def find(self, song: SpotifyLink) -> Optional[str]:
        """O endereço da capa, ou ``None``. Quem desiste de esperar não cancela a pergunta."""
        if (known := self._known.get(song.id)) is not None:
            return known
        if song.id in self._misses:
            return None
        if (flight := self._flights.get(song.id)) is None:
            if self._clock() < self._paused_until:
                return None
            flight = self._flights[song.id] = asyncio.get_running_loop().create_task(self._ask(song))
            flight.add_done_callback(lambda _: self._flights.pop(song.id, None))
        return await asyncio.shield(flight)

    async def _ask(self, song: SpotifyLink) -> Optional[str]:
        url = yarl.URL.build(scheme="https", host=OPEN_HOST, path="/oembed", query={"url": song.url})
        try:
            body = await asyncio.wait_for(self._fetch(url), COVER_TOTAL_TIMEOUT_S + 1)
            image = read_field(body, "thumbnail_url")
            if not is_song_art(image):
                raise CoverError("url")
        except CoverError as error:
            if error.status == TOO_MANY:
                self._paused_until = max(self._paused_until, self._clock() + retry_after_seconds(error.retry_after))
            return self._failed(song, error.code)
        except TimeoutError:
            return self._failed(song, "deadline")
        except OSError, aiohttp.ClientError:
            return self._failed(song, "network")
        except Exception:  # noqa: BLE001 - quem pede nunca vê exceção; só o código fixo vai ao log
            return self._failed(song, "internal")
        self._known[song.id] = image
        return image

    def _failed(self, song: SpotifyLink, code: str) -> None:
        self._misses[song.id] = True
        logger.warning("Capa da música do Spotify não achada (%s)", code)

    async def fill(self, track: Any, *, wait_s: float = MESSAGE_WAIT_S) -> None:
        """Põe na faixa que começou a capa dela, se ela não tem uma, para a mensagem do Discord. Sem resposta a tempo fica a imagem de antes."""
        song = song_link(track.uri)
        if song is None or is_song_art(track.thumb, getattr(track.playlist, "thumb", None)):
            return
        try:
            image = await asyncio.wait_for(self.find(song), wait_s)
        except TimeoutError:
            return
        if image is not None:
            track.info["artworkUrl"] = image
            track.info.get("extra", {}).pop(
                "thumb", None
            )  # na faixa refeita de uma playlist, a imagem guardada vem antes desta

    async def aclose(self) -> None:
        flights = list(self._flights.values())
        for flight in flights:
            flight.cancel()
        await asyncio.gather(*flights, return_exceptions=True)


_ART: Optional[SongArt] = None


def song_art() -> SongArt:
    """A instância do processo: o player e as mensagens dividem as perguntas e o que já foi achado."""
    global _ART
    if _ART is None:
        _ART = SongArt()
    return _ART


async def close_song_art() -> None:
    """No encerramento do pool."""
    global _ART
    art, _ART = _ART, None
    if art is not None:
        await art.aclose()
