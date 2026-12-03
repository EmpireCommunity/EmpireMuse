"""O renderizador ``v1`` do ícone da playlist: pixels crus da capa (240 × 240 RGB, já decodificados no worker em sandbox) em PNG
RGBA 128 × 128, disco de 124 px recortado em círculo, aro de 8 px ``#986EF7`` por cima e borda antisserrilhada (desenho em 4× reduzido
com LANCZOS).

O pai NUNCA abre bytes de fora aqui: a entrada é conferida pelo tamanho e lida com ``frombytes``. A saída é PNG sem metadado (sem
tEXt, iTXt nem tIME), com o tamanho conferido antes do upload, e o nome sai dos pixels RGBA finais (``plc_`` + 20 hex).
"""

from __future__ import annotations

import io
from typing import NamedTuple

from PIL import Image, ImageDraw

from empiremuse.rules.cover import COVER_RAW_BYTES, COVER_SIDE
from empiremuse.rules.playlist_cover import (
    DISC_DIAMETER,
    EMOJI_MAX_BYTES,
    EMOJI_SIDE,
    RING_COLOR,
    RING_WIDTH,
    cover_key_for,
)

SUPERSAMPLE = 4


class IconError(Exception):
    """``code``: ``render`` (entrada fora do tamanho) ou ``too_big`` (PNG acima de 256 KiB)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Icon(NamedTuple):
    cover_key: str
    png: bytes


def render_icon(raw_rgb: bytes) -> Icon:
    """O ícone ``v1`` dos pixels crus da capa. ``IconError`` se a entrada não tem exatamente 240 × 240 × 3 bytes ou se o PNG passa do teto."""
    if not isinstance(raw_rgb, (bytes, bytearray)) or len(raw_rgb) != COVER_RAW_BYTES:
        raise IconError("render")
    art = Image.frombytes("RGB", (COVER_SIDE, COVER_SIDE), bytes(raw_rgb))
    side = EMOJI_SIDE * SUPERSAMPLE
    margin = (EMOJI_SIDE - DISC_DIAMETER) // 2 * SUPERSAMPLE
    disc = DISC_DIAMETER * SUPERSAMPLE
    box = (margin, margin, margin + disc - 1, margin + disc - 1)

    mask = Image.new("L", (side, side), 0)
    ImageDraw.Draw(mask).ellipse(box, fill=255)
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    region = (margin, margin, margin + disc, margin + disc)
    canvas.paste(art.resize((disc, disc), Image.Resampling.LANCZOS), region[:2], mask.crop(region))
    ImageDraw.Draw(canvas).ellipse(box, outline=(*RING_COLOR, 255), width=RING_WIDTH * SUPERSAMPLE)
    icon = canvas.resize((EMOJI_SIDE, EMOJI_SIDE), Image.Resampling.LANCZOS)

    key = cover_key_for(icon.tobytes())
    buffer = io.BytesIO()
    icon.save(buffer, format="PNG", optimize=True)  # sem ``pnginfo``: nenhum bloco de texto nem de data
    png = buffer.getvalue()
    if len(png) > EMOJI_MAX_BYTES:
        raise IconError("too_big")
    return Icon(key, png)
