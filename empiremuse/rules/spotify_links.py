"""O único leitor de links do Spotify: ``https``, host por igualdade, sem porta nem usuário. Regra pura.

Nada do link recebido é repassado: o que o bot mostra ou abre é ``SpotifyLink.url``, montado do tipo e do id. O link curto só diz para
onde apontar a única requisição; o destino dele passa por ``parse_link`` como qualquer outro link.
"""

from __future__ import annotations

import re
from typing import NamedTuple, Optional
from urllib.parse import quote, unquote

from empiremuse.rules.text import has_control_or_format
from empiremuse.rules.urls import split_link

OPEN_HOST = "open.spotify.com"
SHORT_HOST = "spotify.link"

ALBUM, PLAYLIST, ARTIST, TRACK, USER = "album", "playlist", "artist", "track", "user"
MEDIA_KINDS = frozenset({ALBUM, PLAYLIST, ARTIST, TRACK})

USER_ID_MAX = 64

_MEDIA_ID = re.compile(r"[A-Za-z0-9]{1,64}")
# o id inteiro: o mosaico de uma playlist é uma fila de ids de álbum, e o da playlist, do artista e do episódio têm outro começo
_ALBUM_ART = re.compile(r"https://(?:i\.scdn\.co|[a-z0-9-]{1,63}\.spotifycdn\.com)/image/ab67616d[0-9a-f]{32}")
_LOCALE = re.compile(r"intl-[a-z]{2}(?:-(?:[a-z]{2}|[0-9]{3}))?", re.IGNORECASE)


class SpotifyLink(NamedTuple):
    kind: str
    id: str  # o de ``user`` já decodificado

    @property
    def url(self) -> str:
        segment = quote(self.id, safe="")
        if segment.endswith("."):  # no fim do link o ponto seria lido como pontuação (``split_link``)
            segment = f"{segment[:-1]}%2E"
        return f"https://{OPEN_HOST}/{self.kind}/{segment}"


def valid_user_id(value: object) -> bool:
    """Serve como UM segmento de caminho? (codificado na hora de montar o link)"""
    return (
        isinstance(value, str)
        and 1 <= len(value) <= USER_ID_MAX
        and value not in (".", "..")
        and not has_control_or_format(value)
    )


def _user(segment: str) -> Optional[SpotifyLink]:
    try:
        user_id = unquote(segment, errors="strict")
    except UnicodeDecodeError:
        return None
    return SpotifyLink(USER, user_id) if valid_user_id(user_id) else None


def parse_link(raw: object) -> Optional[SpotifyLink]:
    """Álbum, playlist, artista, faixa ou perfil de ``open.spotify.com``; ``None`` para todo o resto."""
    parts = split_link(raw, ("https",), (OPEN_HOST,))
    if parts is None:
        return None
    segments = parts.path.split("/")[1:]
    if segments and segments[0].lower() == "embed":
        segments = segments[1:]
    if segments and _LOCALE.fullmatch(segments[0]):
        segments = segments[1:]
    if len(segments) >= 4 and segments[0] == USER and segments[2] == PLAYLIST:
        segments = segments[2:]  # o formato antigo: /user/<dono>/playlist/<id>
    if len(segments) < 2:
        return None
    kind, ident = segments[0], segments[1]
    if kind == USER:
        return _user(ident)
    return SpotifyLink(kind, ident) if kind in MEDIA_KINDS and _MEDIA_ID.fullmatch(ident) else None


def song_link(raw: object) -> Optional[SpotifyLink]:
    """O link de uma música do Spotify; ``None`` para todo o resto."""
    link = parse_link(raw)
    return link if link is not None and link.kind == TRACK else None


def is_song_art(image: object, collection: object = None) -> bool:
    """A imagem é a de uma música, isto é, a capa de um álbum? As de playlist já foram parar nas músicas (T-1240). ``collection``: a imagem da
    playlist de onde a música veio, que numa playlist curta é a do álbum da primeira."""
    return isinstance(image, str) and image != collection and _ALBUM_ART.fullmatch(image) is not None


def short_link(raw: object) -> Optional[str]:
    """O link curto de ``spotify.link`` pronto para a requisição (host fixo, caminho e consulta dele), ou ``None``."""
    parts = split_link(raw, ("https",), (SHORT_HOST,))
    if parts is None or not parts.path.strip("/"):
        return None
    return f"https://{SHORT_HOST}{parts.path}" + (f"?{parts.query}" if parts.query else "")


def http_short_link(raw: object) -> bool:
    """É um link curto que só não vale por ser ``http``? (para dizer isso a quem colou)"""
    if not isinstance(raw, str):
        return False
    scheme, separator, rest = raw.strip().partition("://")
    return bool(separator) and scheme.lower() == "http" and short_link(f"https://{rest}") is not None
