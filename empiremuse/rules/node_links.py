"""Os links de playlist que o bot lê por inteiro antes de pedir ao nó de áudio. Regra pura.

Um link lido vira ``NodeLink``: a chave do cache, o link enviado ao nó e o link que aparece na playlist saem dos mesmos ids. O resto vai
ao nó como veio, sem chave, e ``shown_url`` diz se o link recebido pode aparecer junto do resultado.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import NamedTuple, Optional
from urllib.parse import SplitResult, parse_qsl, unquote

from empiremuse.rules.spotify_links import ALBUM, ARTIST, OPEN_HOST, PLAYLIST, SHORT_HOST, parse_link
from empiremuse.rules.urls import split_link

YOUTUBE, SPOTIFY, DEEZER, SOUNDCLOUD = "youtube", "spotify", "deezer", "soundcloud"

WEB_SCHEMES = frozenset({"http", "https"})
YOUTUBE_MUSIC_HOST = "music.youtube.com"
YOUTUBE_SHORT_HOSTS = frozenset({"youtu.be", "www.youtu.be"})
YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", YOUTUBE_MUSIC_HOST}) | YOUTUBE_SHORT_HOSTS
DEEZER_HOSTS = frozenset({"deezer.com", "www.deezer.com"})
SOUNDCLOUD_HOSTS = frozenset({"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com"})

# Os sites de cada fonte que chega ao nó por plugin. Fonte fora daqui: o link recebido aparece sempre.
SOURCE_HOSTS = {
    SPOTIFY: frozenset({OPEN_HOST, SHORT_HOST}),
    DEEZER: DEEZER_HOSTS | {"deezer.page.link", "link.deezer.com"},
    "applemusic": frozenset({"music.apple.com", "www.music.apple.com", "geo.music.apple.com"}),
    "tidal": frozenset({"tidal.com", "www.tidal.com", "listen.tidal.com"}),
    "yandexmusic": frozenset(f"music.yandex.{domain}" for domain in ("ru", "com", "kz", "by", "uz")),
    "jiosaavn": frozenset({"jiosaavn.com", "www.jiosaavn.com"}),
    "qobuz": frozenset({"qobuz.com", "www.qobuz.com", "open.qobuz.com", "play.qobuz.com"}),
    "vkmusic": frozenset({"vk.com", "www.vk.com", "m.vk.com", "vk.ru", "www.vk.ru", "m.vk.ru"}),
}

_YOUTUBE_VIDEO = re.compile(r"[A-Za-z0-9_-]{11}")
_YOUTUBE_VIDEO_PATHS = frozenset({"shorts", "live", "embed"})  # ``/shorts/<id>``: o mesmo que ``/watch?v=<id>``
_YOUTUBE_LIST = re.compile(r"[A-Za-z0-9_-]{2,64}")
_DEEZER_KINDS = frozenset({PLAYLIST, ALBUM, ARTIST})
_DEEZER_LOCALE = re.compile(r"[A-Za-z]{2}")
_DEEZER_ID = re.compile(r"[0-9]{1,20}")
_SOUNDCLOUD_SLUG = re.compile(r"[A-Za-z0-9_-]{1,128}")


class NodeLink(NamedTuple):
    source: str  # o ``sourceName`` das faixas deste link
    url: str
    cache_key: Optional[str] = None
    playlist: str = ""  # só do YouTube, como ``video``
    video: str = ""

    @property
    def playlist_url(self) -> str:
        """O link só da playlist (o do YouTube pode trazer também o vídeo por onde ela começa)."""
        return youtube_playlist_url(self.playlist) if self.playlist else self.url


def youtube_playlist_url(playlist: str, host: str = "www.youtube.com") -> str:
    return f"https://{host}/playlist?list={playlist}"


def _segments(parts: SplitResult) -> list[str]:
    return parts.path.rstrip("/").split("/")[1:]


def _youtube(parts: SplitResult) -> Optional[NodeLink]:
    if ";" in parts.query:
        return None
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    lists = [value for name, value in pairs if name == "list"]
    videos = [value for name, value in pairs if name == "v"]
    if len(lists) != 1 or not _YOUTUBE_LIST.fullmatch(lists[0]):
        return None

    host, segments = parts.netloc.lower(), _segments(parts)
    playlist, site = lists[0], YOUTUBE_MUSIC_HOST if host == YOUTUBE_MUSIC_HOST else "www.youtube.com"
    key = None if playlist.startswith("RD") else f"youtube:{playlist}"  # RD: o mix muda a cada pedido

    if host in YOUTUBE_SHORT_HOSTS:
        videos = segments
    elif len(segments) == 2 and segments[0] in _YOUTUBE_VIDEO_PATHS and segments[1] != "videoseries":
        videos = segments[1:]
    elif segments in (["playlist"], ["embed", "videoseries"]):
        return NodeLink(YOUTUBE, youtube_playlist_url(playlist, site), key, playlist)
    elif segments != ["watch"]:
        return None
    if len(videos) != 1 or not _YOUTUBE_VIDEO.fullmatch(videos[0]):
        return None
    return NodeLink(YOUTUBE, f"https://{site}/watch?v={videos[0]}&list={playlist}", key, playlist, videos[0])


def _deezer(parts: SplitResult) -> Optional[NodeLink]:
    segments = _segments(parts)
    if len(segments) == 3 and _DEEZER_LOCALE.fullmatch(segments[0]):
        segments = segments[1:]
    if len(segments) != 2 or segments[0] not in _DEEZER_KINDS or not _DEEZER_ID.fullmatch(segments[1]):
        return None
    kind, ident = segments
    return NodeLink(DEEZER, f"https://www.deezer.com/{kind}/{ident}", f"deezer:{kind}:{ident}")


def _soundcloud(parts: SplitResult) -> Optional[NodeLink]:
    segments = _segments(parts)
    if len(segments) != 3 or segments[1] != "sets" or "secret_token" in unquote(parts.query):
        return None
    user, _, name = segments
    if not _SOUNDCLOUD_SLUG.fullmatch(user) or not _SOUNDCLOUD_SLUG.fullmatch(name):
        return None
    return NodeLink(SOUNDCLOUD, f"https://soundcloud.com/{user}/sets/{name}", f"soundcloud:{user}:{name}")


def read_node_link(raw: object) -> Optional[NodeLink]:
    """O link lido por inteiro (site, caminho e ids conhecidos), ou ``None``: o texto vai ao nó como veio."""
    if link := parse_link(raw):
        key = f"spotify:{link.kind}:{link.id}" if link.kind in (ALBUM, PLAYLIST, ARTIST) else None
        return NodeLink(SPOTIFY, link.url, key)
    for hosts, read in ((YOUTUBE_HOSTS, _youtube), (DEEZER_HOSTS, _deezer), (SOUNDCLOUD_HOSTS, _soundcloud)):
        if parts := split_link(raw, WEB_SCHEMES, hosts):
            return read(parts)
    return None


def shown_url(raw: str, sources: Iterable[object]) -> str:
    """O link a mostrar com uma playlist pedida por um link que ``read_node_link`` não leu: o recebido, ou ``""`` se ele não é do site de
    onde as faixas vieram."""
    known = [SOURCE_HOSTS[source] for source in sources if isinstance(source, str) and source in SOURCE_HOSTS]
    return raw if all(split_link(raw, WEB_SCHEMES, hosts) for hosts in known) else ""
