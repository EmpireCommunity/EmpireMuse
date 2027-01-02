"""As músicas bloqueadas pelo dono (aviso de direitos autorais): como uma faixa é reconhecida. Regra pura.

Só por ids exatos: ``<fonte>:<identificador>`` ou o ISRC. Nunca por título nem artista: outra gravação com o mesmo nome continua tocando.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple, Optional
from urllib.parse import parse_qs, urlsplit

from empiremuse.rules.isrc import valid_isrc
from empiremuse.rules.node_links import DEEZER, SPOTIFY, YOUTUBE
from empiremuse.rules.player_links import APPLE, DESTINATION_MAX, TIDAL, PlayerLink, read_track_link

COPYRIGHT = "copyright"
REASONS = (COPYRIGHT, "illegal", "other")
KEY_MAX = 500
_ISRC_KEY = "isrc:"  # nenhuma fonte do nó tem este nome
_ID_IN_PATH = frozenset({SPOTIFY, DEEZER, TIDAL})  # o fim do link da faixa é o identificador que o nó usa


class Blocked(NamedTuple):
    """Uma música da lista. ``isrc`` vazio: a faixa não trazia um."""

    key: str
    isrc: str
    reason: str
    at: int

    @property
    def keys(self) -> frozenset[str]:
        return frozenset({self.key, _ISRC_KEY + self.isrc} if self.isrc else {self.key})


def track_key(source: object, identifier: object) -> Optional[str]:
    """``<fonte>:<identificador>``, ou ``None`` se um dos dois falta ou não serve de id."""
    if not isinstance(source, str) or not isinstance(identifier, str) or not source or not identifier:
        return None
    key = f"{source}:{identifier}"
    return key if len(key) <= KEY_MAX and key.isprintable() and " " not in key else None


def link_key(raw: object) -> Optional[str]:
    """A chave que o próprio link da faixa diz. ``None`` onde o link não traz o id (SoundCloud, Bandcamp) ou não é o de uma faixa."""
    link: Optional[PlayerLink] = read_track_link(raw, DESTINATION_MAX)
    if link is None:
        return None
    parts = urlsplit(link.url)
    last = parts.path.rpartition("/")[2]
    if link.source == YOUTUBE:
        return track_key(YOUTUBE, parse_qs(parts.query).get("v", [""])[0])
    if link.source == APPLE:
        return track_key(APPLE, parse_qs(parts.query).get("i", [last])[0])
    return track_key(link.source, last) if link.source in _ID_IN_PATH else None


def keys_of(info: Mapping[str, Any]) -> frozenset[str]:
    """Tudo o que identifica a faixa: o id dela, o do link (a música salva pode ter só ele) e o ISRC."""
    isrc = valid_isrc(info.get("isrc"))
    found = (track_key(info.get("sourceName"), info.get("identifier")), link_key(info.get("uri")))
    return frozenset(key for key in (*found, _ISRC_KEY + isrc if isrc else None) if key)


def blocked_from_doc(doc: Mapping[str, Any]) -> Optional[Blocked]:
    """O registro, ou ``None`` sem uma chave. O resto ilegível não desbloqueia a música."""
    source, _, identifier = str(doc.get("_id") or "").partition(":")
    if (key := track_key(source, identifier)) is None:
        return None
    reason, at = doc.get("reason"), doc.get("at")
    return Blocked(
        key,
        valid_isrc(doc.get("isrc")) or "",
        reason if reason in REASONS else "other",
        at if isinstance(at, int) and not isinstance(at, bool) and at >= 0 else 0,
    )


def log_id(key: str) -> str:
    """A chave para o log. A de um arquivo solto é o endereço dele, que não vai ao log."""
    return "http" if key.startswith(("http:", "local:")) else key
