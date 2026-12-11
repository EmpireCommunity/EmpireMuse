"""Busca e desenho do ícone da playlist (Alto): o metadado usa o núcleo do ``CoverFetcher`` com 64 KiB, JSON objeto, um campo e sem
redirect (IC2); a arte só sai para o host fixo da plataforma, e ``COVER_HOSTS=*`` não alarga nada (IC3); o worker compõe o alfa sobre
violeta e corta a tarja (IC7); o renderizador só aceita pixels crus do tamanho certo e devolve PNG sem metadado com nome ``plc_``.

Transporte contra um servidor local de verdade (``tests.audio.test_radio_logo.http_server``); worker de verdade, no sandbox.
"""

import io

import pytest
import yarl
from PIL import Image

from empiremuse.rules.cover import COVER_RAW_BYTES, HostRule
from empiremuse.rules.playlist_cover import (
    ALL_PLATFORMS,
    EMOJI_MAX_BYTES,
    META_CONTENT_TYPES,
    META_MAX_BYTES,
    classify,
    is_plc_name,
    plc_name,
)
from empiremuse.utils.music.cover_fetch import CoverError, CoverFetcher
from empiremuse.utils.music.covers import decode_in_worker
from empiremuse.utils.music.playlist_cover_icon import IconError, render_icon
from empiremuse.utils.music.playlist_cover_source import EgressGate, PlaylistCoverSource, meta_url, read_field
from tests.audio.test_radio_logo import http_server

pytestmark = pytest.mark.critical

SOURCE = classify("https://www.youtube.com/playlist?list=PLabcdef", ALL_PLATFORMS)
LOCAL = HostRule(False, frozenset({"meta.test"}), frozenset())


def reply(body: bytes, *, status="200 OK", ctype="application/json", length=True, extra="") -> bytes:
    head = f"HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\n{extra}"
    if length:
        head += f"Content-Length: {len(body)}\r\n"
    return head.encode() + b"Connection: close\r\n\r\n" + body


async def loopback(host, port):
    return ["127.0.0.1"]


def meta_fetcher(port: int) -> CoverFetcher:
    return CoverFetcher(
        LOCAL,
        resolve=loopback,
        public=lambda address: True,
        scheme="http",
        port=port,
        max_bytes=META_MAX_BYTES,
        accept="application/json",
        content_types=META_CONTENT_TYPES,
    )


def test_the_metadata_url_is_encoded_by_yarl_and_carries_only_the_id():
    url = meta_url(SOURCE)

    assert (url.host, url.path) == ("www.youtube.com", "/oembed")
    assert url.query["url"] == "https://www.youtube.com/playlist?list=PLabcdef"
    assert "list%3DPLabcdef" in str(url) and "&list=" not in str(url)


BIG = b"{" + b" " * (65 * 1024) + b"}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (reply(b"", status="302 Found", extra="Location: http://127.0.0.1/\r\n"), "redirect"),
        (reply(BIG), "size"),
        (reply(BIG, length=False), "size"),  # sem Content-Length: conta o que chega
        (reply(b'{"thumbnail_url": "https://i.ytimg.com/a.jpg"}', ctype="text/html"), "format"),
        (reply(b"{}", status="404 Not Found"), "status"),
    ],
    ids=["3xx", "65KiB", "65KiB-sem-tamanho", "content-type", "404"],
)
async def test_the_metadata_fetch_refuses_redirects_big_bodies_and_non_json(raw, code):
    async with http_server(raw) as (port, _seen):
        with pytest.raises(CoverError) as raised:
            await meta_fetcher(port)(yarl.URL("https://meta.test/oembed"))

    assert raised.value.code == code


@pytest.mark.asyncio
async def test_the_metadata_fetch_returns_the_body_with_the_json_accept_header():
    async with http_server(reply(b'{"a": 1}', ctype="application/json; charset=utf-8")) as (port, seen):
        body = await meta_fetcher(port)(yarl.URL("https://meta.test/oembed?format=json"))

    assert body == b'{"a": 1}' and b"Accept: application/json" in seen[0]


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (b"[1, 2]", "meta_json"),
        (b"nao e json", "meta_json"),
        (b"[" * 100_000 + b"]" * 100_000, "meta_json"),
        (b'{"title": "x"}', "meta_field"),
        (b'{"thumbnail_url": 7}', "meta_field"),
        (b'{"thumbnail_url": "' + b"a" * 2049 + b'"}', "meta_field"),
    ],
)
def test_only_one_text_field_of_a_json_object_is_read(body, code):
    with pytest.raises(CoverError) as raised:
        read_field(body, "thumbnail_url")

    assert raised.value.code == code


class Recorder:
    """Fábrica de ``fetch`` falsa: guarda as listas de hosts pedidas e responde por ordem."""

    def __init__(self, *bodies: bytes):
        self.bodies, self.rules, self.urls = list(bodies), [], []

    def __call__(self, hosts, **kwargs):
        self.rules.append(hosts)

        async def fetch(url):
            self.urls.append(str(url))
            return self.bodies.pop(0)

        return fetch


async def no_wait(_seconds):
    return None


def source_with(recorder) -> PlaylistCoverSource:
    async def fake_decode(fmt, data):
        return b"\x01" * COVER_RAW_BYTES

    return PlaylistCoverSource(fetcher=recorder, decode=fake_decode, gate=EgressGate(sleep=no_wait))


@pytest.mark.asyncio
async def test_cover_hosts_star_never_widens_the_art_hosts_and_an_outside_host_never_connects(monkeypatch):
    monkeypatch.setenv("COVER_HOSTS", "*")
    recorder = Recorder(b'{"thumbnail_url": "https://evil.example/a.jpg"}')

    with pytest.raises(CoverError) as raised:
        await source_with(recorder).pixels(SOURCE)

    assert raised.value.code == "host"
    assert recorder.rules == [HostRule(False, frozenset({"www.youtube.com"}), frozenset())]  # só o metadado saiu
    assert len(recorder.urls) == 1


@pytest.mark.asyncio
async def test_the_art_uses_the_fixed_platform_list_and_reaches_the_decoder():
    png = io.BytesIO()
    Image.new("RGB", (8, 8)).save(png, format="PNG")
    recorder = Recorder(b'{"thumbnail_url": "https://i.ytimg.com/vi/x/hqdefault.jpg"}', png.getvalue())

    pixels = await source_with(recorder).pixels(SOURCE)

    assert len(pixels) == COVER_RAW_BYTES
    assert recorder.rules[1] == HostRule(False, frozenset({"i.ytimg.com"}), frozenset())
    assert recorder.urls[1] == "https://i.ytimg.com/vi/x/hqdefault.jpg"


SP_ID = "37i9dQZF1DXcBWIGoYBM5M"


@pytest.mark.asyncio
async def test_a_spotify_playlist_goes_end_to_end_through_the_oembed_and_only_i_scdn_co():
    """Spotify ligado por decisão do dono: classificado por padrão, oEmbed montado só do id, arte só de ``i.scdn.co``."""
    source = classify(f"https://open.spotify.com/intl-pt/playlist/{SP_ID}?si=x&url=https://evil.example")
    png = io.BytesIO()
    Image.new("RGB", (8, 8)).save(png, format="PNG")
    art = f"https://i.scdn.co/image/ab67706c0000{'0' * 28}"
    recorder = Recorder(f'{{"thumbnail_url": "{art}"}}'.encode(), png.getvalue())

    pixels = await source_with(recorder).pixels(source)
    outside = Recorder(b'{"thumbnail_url": "https://mosaic.scdn.co/640/abc"}')
    with pytest.raises(CoverError) as raised:
        await source_with(outside).pixels(source)

    assert source is not None and source.field == "thumbnail_url"
    url = meta_url(source)
    assert (url.host, url.path, dict(url.query)) == (
        "open.spotify.com",
        "/oembed",
        {"url": f"https://open.spotify.com/playlist/{SP_ID}"},
    )
    assert recorder.urls == [str(url), art] and len(pixels) == COVER_RAW_BYTES
    assert recorder.rules == [
        HostRule(False, frozenset({"open.spotify.com"}), frozenset()),
        HostRule(False, frozenset({"i.scdn.co"}), frozenset()),
    ]
    assert raised.value.code == "host" and len(outside.urls) == 1  # outro host do Spotify nunca conecta


@pytest.mark.asyncio
async def test_a_gif_never_reaches_the_decoder():
    gif = io.BytesIO()
    Image.new("RGB", (8, 8)).save(gif, format="GIF")
    recorder = Recorder(b'{"thumbnail_url": "https://i.ytimg.com/a.gif"}', gif.getvalue())

    with pytest.raises(CoverError) as raised:
        await source_with(recorder).pixels(SOURCE)

    assert raised.value.code == "format"


@pytest.mark.asyncio
async def test_the_egress_gate_spaces_requests_by_one_second():
    now = [100.0]
    waits: list[float] = []

    async def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds

    gate = EgressGate(clock=lambda: now[0], sleep=sleep)

    async def call():
        return b""

    await gate.run(call)
    await gate.run(call)

    assert waits == [1.0]


@pytest.mark.asyncio
async def test_the_worker_composes_transparency_over_violet():
    buffer = io.BytesIO()
    Image.new("RGBA", (200, 200), (0, 0, 0, 0)).save(buffer, format="PNG")

    out = await decode_in_worker("PNG", buffer.getvalue())

    assert Image.frombytes("RGB", (240, 240), out).getpixel((10, 10)) == (0x8B, 0x5C, 0xF6)


@pytest.mark.asyncio
async def test_the_worker_trims_the_dark_letterbox_of_a_thumbnail():
    thumb = Image.new("RGB", (480, 360), (0, 0, 0))  # o hqdefault do YouTube: 16:9 dentro de 4:3, com tarja
    thumb.paste((200, 30, 30), (0, 45, 480, 315))
    buffer = io.BytesIO()
    thumb.save(buffer, format="PNG")

    image = Image.frombytes("RGB", (240, 240), await decode_in_worker("PNG", buffer.getvalue()))

    assert image.getpixel((120, 1))[0] > 150 and image.getpixel((120, 238))[0] > 150


def test_the_renderer_draws_a_128_rgba_png_without_metadata_named_plc():
    icon = render_icon(bytes(range(256)) * (COVER_RAW_BYTES // 256) + b"\x00" * (COVER_RAW_BYTES % 256))
    image = Image.open(io.BytesIO(icon.png))

    assert image.size == (128, 128) and image.mode == "RGBA"
    assert not image.text and not {"tIME", "tEXt", "iTXt"} & set(image.info)
    assert image.getpixel((0, 0))[3] == 0 and image.getpixel((64, 6))[:3] == (0x98, 0x6E, 0xF7)  # meio do aro
    assert is_plc_name(plc_name(icon.cover_key)) and len(icon.png) <= EMOJI_MAX_BYTES
    assert render_icon(b"\x05" * COVER_RAW_BYTES).cover_key == render_icon(b"\x05" * COVER_RAW_BYTES).cover_key


@pytest.mark.parametrize("raw", [b"", b"\x00" * (COVER_RAW_BYTES - 1), b"\x00" * (COVER_RAW_BYTES + 1), "texto"])
def test_the_renderer_refuses_pixels_of_the_wrong_size(raw):
    with pytest.raises(IconError) as raised:
        render_icon(raw)

    assert raised.value.code == "render"
