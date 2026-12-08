"""A capa de uma playlist do servidor, para o ícone ``plc_*`` (PI-60). Roda só em segundo plano: o render nunca espera por ela.

1. **Metadado (IC1, IC2):** a URL vem MONTADA pelo ``rules.playlist_cover.classify`` (host, caminho e pares da query) e o ``yarl`` codifica
   os parâmetros; a busca usa o núcleo do ``CoverFetcher`` com o host do metadado como única entrada da lista, IP público fixado, sem
   proxy nem cookie, sem redirect (3xx = sem capa), 5 s, corpo contado até 64 KiB e ``Content-Type`` JSON. O corpo passa por
   ``json.loads`` que só aceita objeto, e só UM campo de texto de até 2048 caracteres é lido. Nunca ``bot.session``.
2. **Arte (IC3):** o campo lido passa por ``cover_url`` e pela lista FIXA de hosts da plataforma (``ART_HOSTS``); o ``COVER_HOSTS`` das
   skins não é lido, nem quando vale ``*``. Fora da lista: sem capa e sem conexão.
3. **Decodificação (IC7):** só JPEG, PNG e WEBP, no worker em sandbox (``decode_in_worker``); aqui chegam só os 240 × 240 RGB crus.
4. **Saída própria (I-T11):** uma vaga e cerca de 1 pedido por segundo no processo, separada do orçamento das skins de imagem.

Toda falha é ``CoverError(code)`` com código fixo; a URL, o ``thumbnail_url`` e o corpo nunca vão ao log.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import Optional

import yarl

from empiremuse.rules.cover import COVER_FORMATS, COVER_RAW_BYTES, HostRule
from empiremuse.rules.playlist_cover import (
    ART_HOSTS,
    EGRESS_PER_SECOND,
    META_CONTENT_TYPES,
    META_FIELD_MAX,
    META_MAX_BYTES,
    CoverSource,
    art_host_allowed,
)
from empiremuse.utils.music.cover_fetch import CoverError, CoverFetcher, cover_url
from empiremuse.utils.music.covers import decode_in_worker
from empiremuse.utils.radio.logo import detect_format

Fetch = Callable[[yarl.URL], Awaitable[bytes]]
FetcherFactory = Callable[..., Fetch]
Decode = Callable[[str, bytes], Awaitable[bytes]]
Sleep = Callable[[float], Awaitable[object]]


def meta_url(source: CoverSource) -> yarl.URL:
    """A URL do metadado montada do id (o ``yarl`` codifica cada parâmetro); nada da URL gravada é repassado."""
    return yarl.URL.build(scheme="https", host=source.meta_host, path=source.meta_path, query=source.meta_query or None)


def meta_hosts(source: CoverSource) -> HostRule:
    return HostRule(False, frozenset({source.meta_host}), frozenset())


def art_hosts(platform: str) -> HostRule:
    rule = ART_HOSTS[platform]
    return HostRule(False, rule.exact, rule.suffixes)


def read_field(body: bytes, field: str) -> str:
    """O único campo de texto lido do metadado. ``meta_json`` se não for um objeto JSON; ``meta_field`` se o campo faltar, não for texto
    ou passar de 2048 caracteres."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError) as error:
        raise CoverError("meta_json") from error
    if not isinstance(data, dict):
        raise CoverError("meta_json")
    value = data.get(field)
    if not isinstance(value, str) or not value or len(value) > META_FIELD_MAX:
        raise CoverError("meta_field")
    return value


class EgressGate:
    """Uma vaga e no mínimo ``1 / EGRESS_PER_SECOND`` segundos entre o início de dois pedidos, no processo (espera, não recusa: é
    segundo plano)."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Sleep = asyncio.sleep,
        per_second: float = EGRESS_PER_SECOND,
    ) -> None:
        self._lock = asyncio.Lock()
        self._clock, self._sleep, self._gap = clock, sleep, 1.0 / per_second
        self._next = 0.0

    async def run(self, call: Callable[[], Awaitable[bytes]]) -> bytes:
        async with self._lock:
            wait = self._next - self._clock()
            if wait > 0:
                await self._sleep(wait)
            self._next = self._clock() + self._gap
            return await call()


def _default_fetcher(hosts: HostRule, **kwargs: object) -> Fetch:
    return CoverFetcher(hosts, **kwargs)  # type: ignore[arg-type]


class PlaylistCoverSource:
    """Os pixels crus (240 × 240 RGB) da capa de uma ``CoverSource``. ``fetcher`` e ``decode`` são trocados nos testes."""

    def __init__(
        self,
        *,
        fetcher: FetcherFactory = _default_fetcher,
        decode: Decode = decode_in_worker,
        gate: Optional[EgressGate] = None,
    ) -> None:
        self._fetcher, self._decode = fetcher, decode
        self._gate = gate or EgressGate()
        self._worker_lock = asyncio.Lock()

    async def _meta(self, source: CoverSource) -> str:
        fetch = self._fetcher(
            meta_hosts(source), max_bytes=META_MAX_BYTES, accept="application/json", content_types=META_CONTENT_TYPES
        )
        body = await self._gate.run(lambda: fetch(meta_url(source)))
        return read_field(body, source.field)

    async def _art(self, platform: str, raw: str) -> bytes:
        url = cover_url(raw)
        if url is None:
            raise CoverError("art_url")
        if not art_host_allowed(platform, url.raw_host or ""):
            raise CoverError("host")  # antes de qualquer resolução ou conexão
        fetch = self._fetcher(art_hosts(platform))
        return await self._gate.run(lambda: fetch(url))

    async def pixels(self, source: CoverSource) -> bytes:
        """Os 172.800 bytes RGB da capa, ou ``CoverError``."""
        body = await self._art(source.platform, await self._meta(source))
        fmt = detect_format(body[:16])
        if fmt not in COVER_FORMATS:
            raise CoverError("format")
        async with self._worker_lock:
            pixels = await self._decode(fmt, body)
        if len(pixels) != COVER_RAW_BYTES:
            raise CoverError("decode")
        return pixels
