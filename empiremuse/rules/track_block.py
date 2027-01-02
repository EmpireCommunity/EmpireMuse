"""As músicas bloqueadas pelo dono (aviso de direitos autorais): como uma faixa é reconhecida. Regra pura.

Só por ids exatos: ``<fonte>:<identificador>`` ou o ISRC. Nunca por título nem artista: outra gravação com o mesmo nome continua tocando.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple, Optional
from urllib.parse import parse_qs, urlsplit

from empiremuse.rules.isrc import valid_isrc
from empiremuse.rules.node_links import DEEZER, SOUNDCLOUD, SPOTIFY, YOUTUBE
from empiremuse.rules.player_links import APPLE, DESTINATION_MAX, TIDAL, PlayerLink, read_track_link

COPYRIGHT = "copyright"
REASONS = (COPYRIGHT, "illegal", "other")
KEY_MAX = 500
_ISRC_KEY = "isrc:"  # nenhuma fonte do nó tem este nome
_ID_IN_PATH = frozenset({SPOTIFY, DEEZER, TIDAL})  # o fim do link da faixa é o identificador que o nó usa
# quem distribui informa o ISRC; no SoundCloud, quem enviou a faixa o escreve
_ISRC_SOURCES = frozenset({SPOTIFY, DEEZER, TIDAL, APPLE})
_LOGGED = _ISRC_SOURCES | {YOUTUBE}  # o id não diz nada da música; o das outras fontes leva o nome ou o endereço dela
# arquivo solto: o endereço pode trazer uma assinatura, e outro parâmetro o mudaria
_NO_KEY = frozenset({"http", "local"})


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
    if source in _NO_KEY:
        return None
    key = f"{source}:{identifier}"
    return key if len(key) <= KEY_MAX and key.isprintable() and " " not in key else None


def link_key(raw: object) -> Optional[str]:
    """A chave que o próprio link da faixa diz. ``None`` onde o link não traz o id (Bandcamp) ou não é o de uma faixa."""
    link: Optional[PlayerLink] = read_track_link(raw, DESTINATION_MAX)
    if link is None:
        return None
    parts = urlsplit(link.url)
    last = parts.path.rpartition("/")[2]
    if link.source == YOUTUBE:
        return track_key(YOUTUBE, parse_qs(parts.query).get("v", [""])[0])
    if link.source == SOUNDCLOUD:
        return track_key(SOUNDCLOUD, parts.path.strip("/").lower())
    if link.source == APPLE:
        return track_key(APPLE, parse_qs(parts.query).get("i", [last])[0])
    return track_key(link.source, last) if link.source in _ID_IN_PATH else None


def main_key(info: Mapping[str, Any]) -> Optional[str]:
    """A chave com que a faixa entra na lista. No SoundCloud o identificador do nó é o endereço do áudio, que muda: só vale o link público."""
    if info.get("sourceName") == SOUNDCLOUD:
        return link_key(info.get("uri"))
    return track_key(info.get("sourceName"), info.get("identifier")) or link_key(info.get("uri"))


def trusted_isrc(info: Mapping[str, Any]) -> str:
    """O ISRC que pode entrar na lista, ou ``""``: um falso bloquearia a música de outra pessoa em todos os sites."""
    return (valid_isrc(info.get("isrc")) or "") if info.get("sourceName") in _ISRC_SOURCES else ""


def keys_of(info: Mapping[str, Any]) -> frozenset[str]:
    """Tudo o que identifica a faixa: o id dela, o do link (a música salva pode ter só ele) e o ISRC."""
    isrc = valid_isrc(info.get("isrc"))
    found = (main_key(info), link_key(info.get("uri")))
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
    """A chave para o log; das fontes em que ela não é só um id, o nome da fonte."""
    source = key.partition(":")[0]
    return key if source in _LOGGED else source
