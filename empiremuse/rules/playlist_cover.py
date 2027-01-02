"""Regras puras do ícone da playlist pela capa (emoji de aplicação ``plc_*``, PI-60). Só biblioteca padrão.

- **Classificar e montar, nunca repassar (IC1):** a plataforma sai do host EXATO da URL gravada, numa lista fechada; o id sai por
  regex estrita de casamento inteiro. Daqui sai só ``CoverSource`` (host, caminho e pares da query do metadado, montados do id); quem
  busca monta a URL com o ``yarl`` (que codifica os parâmetros). A URL de entrada nunca é concatenada nem repassada.
- **Plataformas ligadas:** ``ENABLED_PLATFORMS``, as quatro. O Spotify entrou por decisão do dono (2026-12-03), que aceitou o risco:
  os termos dele vetam recortar a arte ou pôr algo por cima (a receita faz os dois) e pedem atribuição, e o oEmbed dele não documenta
  playlist (pode parar sem aviso; aí a playlist só fica na reserva).
- **Hosts de arte por plataforma (IC3):** fixos aqui; o ``COVER_HOSTS`` das skins nunca alarga este caminho.
- **Nome:** ``plc_`` + 20 hex de ``sha256("v1" || pixels RGBA)``; nunca leva texto de usuário e nunca é alvo de ``PATCH``.
- **Cota, despejo e coleta (IC5, IC6):** decisões sobre o índice de uma aplicação e o conjunto de chaves referenciadas.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import NamedTuple, Optional
from urllib.parse import parse_qsl, urlsplit

from empiremuse.rules.playlists import normalize_url

# ---------------------------------------------------------------------- receita e tetos

RECIPE = b"v1"
PLC_PREFIX = "plc_"
COVER_KEY_LEN = 20
_PLC_NAME = re.compile(r"plc_[0-9a-f]{20}")
_COVER_KEY = re.compile(r"[0-9a-f]{20}")

EMOJI_SIDE = 128
EMOJI_MAX_BYTES = 256 * 1024  # teto do Discord; conferido antes do upload
DISC_DIAMETER = 124
RING_WIDTH = 8
RING_COLOR = (0x98, 0x6E, 0xF7)

SOURCE_URL_MAX = 2048
META_MAX_BYTES = 64 * 1024
META_FIELD_MAX = 2048
META_CONTENT_TYPES = frozenset({"application/json"})

PLC_CAP = 1800  # por aplicação: 2000 - 64 estáticos - folga
CREATIONS_PER_HOUR = 60
GUILD_DAILY_BUDGET = 100  # criações por servidor, por aplicação, por dia
UPLOAD_TRIES_PER_DAY = 3  # por chave, por aplicação
REFRESH_MIN_S = 3600.0  # busca da capa por playlist: no máximo 1 por hora
RECHECK_AFTER_S = 7 * 86400.0
RECREATE_COOLDOWN_S = 3600.0  # nem despejar um recém-criado, nem recriar um despejado antes disto
GC_GRACE_S = 600.0
GC_MAX_DELETES = 50
# A origem sem uso fica como lápide até o emoji sair de toda listagem e, no mínimo, por este prazo.
REF_TOMBSTONE_S = 30 * 86400.0
LAST_USED_WRITE_S = 600.0
DAY_S = 86400.0
EGRESS_PARALLEL = 1
EGRESS_PER_SECOND = 1.0

DISCORD_EPOCH_MS = 1420070400000

# Os códigos que vão ao log deste caminho (além dos de ``rules.cover.REASONS``): nunca URL, nome nem ``cover_key`` com servidor.
REASONS = frozenset(
    {
        "source",
        "meta_type",
        "meta_json",
        "meta_field",
        "art_url",
        "render",
        "too_big",
        "blocked",
        "budget",
        "cap",
        "cooldown",
        "tries",
        "upload",
        "name_taken",
        "rate_limited",
        "db",
        "scan",
        "list",
        "delete",
        "unused",
        "internal",
    }
)

# ---------------------------------------------------------------------- plataformas (IC1, IC3)

YOUTUBE, SPOTIFY, DEEZER, SOUNDCLOUD = "youtube", "spotify", "deezer", "soundcloud"
ALL_PLATFORMS = frozenset({YOUTUBE, SPOTIFY, DEEZER, SOUNDCLOUD})
# Spotify ligado por decisão do dono (2026-12-03), apesar dos termos (sem recorte nem sobreposição na arte) e do oEmbed de playlist
# não documentado. Tirar uma plataforma daqui desliga só a busca dela.
ENABLED_PLATFORMS = frozenset({YOUTUBE, SPOTIFY, DEEZER, SOUNDCLOUD})

_YOUTUBE_HOSTS = frozenset({"www.youtube.com", "youtube.com", "m.youtube.com", "music.youtube.com"})
_YOUTUBE_PATHS = frozenset({"/playlist", "/watch"})
_SPOTIFY_HOSTS = frozenset({"open.spotify.com"})
_DEEZER_HOSTS = frozenset({"www.deezer.com", "deezer.com"})
_SOUNDCLOUD_HOSTS = frozenset({"soundcloud.com", "m.soundcloud.com"})

_YOUTUBE_ID = re.compile(r"[A-Za-z0-9_-]{2,64}")
_SPOTIFY_ID = re.compile(r"[A-Za-z0-9]{22}")
_SPOTIFY_LOCALE = re.compile(r"intl-[a-z]{2}")
_DEEZER_ID = re.compile(r"[0-9]{1,20}")
_DEEZER_LOCALE = re.compile(r"[a-z]{2}")
_SOUNDCLOUD_USER = re.compile(r"[a-z0-9_-]{1,64}")
_SOUNDCLOUD_SET = re.compile(r"[a-z0-9_-]{1,128}")


class ArtHosts(NamedTuple):
    exact: frozenset[str]
    suffixes: frozenset[str]  # sem o ``*.``; casam exatamente UM rótulo à esquerda


# Fixos no código (IC3). Spotify: só o host que a documentação oficial mostra (``i.scdn.co``).
ART_HOSTS: Mapping[str, ArtHosts] = {
    YOUTUBE: ArtHosts(frozenset({"i.ytimg.com"}), frozenset()),
    SPOTIFY: ArtHosts(frozenset({"i.scdn.co"}), frozenset()),
    DEEZER: ArtHosts(frozenset(), frozenset({"dzcdn.net"})),
    SOUNDCLOUD: ArtHosts(frozenset(), frozenset({"sndcdn.com"})),
}


class CoverSource(NamedTuple):
    """De onde vem a capa: o metadado montado do id (nunca a URL gravada) e o único campo de texto lido dele."""

    platform: str
    meta_host: str
    meta_path: str
    meta_query: tuple[tuple[str, str], ...]
    field: str


def _segments(path: str) -> Optional[list[str]]:
    """Os segmentos do caminho absoluto, sem vazio no meio nem no fim (``//`` e a barra final ficam de fora)."""
    if not path.startswith("/"):
        return None
    parts = path[1:].split("/")
    return parts if all(parts) else None


def _youtube(path: str, query: str) -> Optional[CoverSource]:
    if path not in _YOUTUBE_PATHS:
        return None
    lists = [value for key, value in parse_qsl(query, keep_blank_values=True) if key == "list"]
    if len(lists) != 1 or not _YOUTUBE_ID.fullmatch(lists[0]):
        return None
    canonical = f"https://www.youtube.com/playlist?list={lists[0]}"
    return CoverSource(YOUTUBE, "www.youtube.com", "/oembed", (("format", "json"), ("url", canonical)), "thumbnail_url")


def _localized(path: str, locale: re.Pattern[str]) -> Optional[list[str]]:
    parts = _segments(path)
    if parts and len(parts) == 3 and locale.fullmatch(parts[0]):
        return parts[1:]
    return parts


def _spotify(path: str) -> Optional[CoverSource]:
    parts = _localized(path, _SPOTIFY_LOCALE)
    if not parts or len(parts) != 2 or parts[0] != "playlist" or not _SPOTIFY_ID.fullmatch(parts[1]):
        return None
    canonical = f"https://open.spotify.com/playlist/{parts[1]}"
    return CoverSource(SPOTIFY, "open.spotify.com", "/oembed", (("url", canonical),), "thumbnail_url")


def _deezer(path: str) -> Optional[CoverSource]:
    parts = _localized(path, _DEEZER_LOCALE)
    if not parts or len(parts) != 2 or parts[0] != "playlist" or not _DEEZER_ID.fullmatch(parts[1]):
        return None
    return CoverSource(DEEZER, "api.deezer.com", f"/playlist/{parts[1]}", (), "picture_xl")


def _soundcloud(path: str) -> Optional[CoverSource]:
    parts = _segments(path)
    if (
        not parts
        or len(parts) != 3
        or parts[1] != "sets"
        or not _SOUNDCLOUD_USER.fullmatch(parts[0])
        or not _SOUNDCLOUD_SET.fullmatch(parts[2])
    ):
        return None
    canonical = f"https://soundcloud.com/{parts[0]}/sets/{parts[2]}"
    return CoverSource(
        SOUNDCLOUD, "soundcloud.com", "/oembed", (("format", "json"), ("url", canonical)), "thumbnail_url"
    )


def _clean_ascii(text: str) -> bool:
    return all(32 < ord(char) < 127 for char in text) and "\\" not in text


def _by_host(host: str, path: str, query: str) -> Optional[CoverSource]:
    if host in _YOUTUBE_HOSTS:
        return _youtube(path, query)
    if host in _SPOTIFY_HOSTS:
        return _spotify(path)
    if host in _DEEZER_HOSTS:
        return _deezer(path)
    if host in _SOUNDCLOUD_HOSTS:
        return _soundcloud(path)
    return None


def classify(url: object, enabled: frozenset[str] = ENABLED_PLATFORMS) -> Optional[CoverSource]:
    """A origem da capa de uma URL de playlist, ou ``None`` (sem capa, sem nenhuma requisição).

    Recusa: não-``https``, porta (mesmo a 443), usuário ou senha, fragmento, espaço, controle, não-ASCII, barra invertida, host fora da
    lista exata (maiúsculas e ponto final inclusive), link curto, id fora da regex e plataforma fora de ``enabled``."""
    if not isinstance(url, str) or not url or len(url) > SOURCE_URL_MAX or not _clean_ascii(url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname or ""
    if parts.scheme != "https" or port is not None or "#" in url or parts.netloc != host:
        return None
    source = _by_host(host, parts.path, parts.query)
    return source if source is not None and source.platform in enabled else None


def art_host_allowed(platform: str, host: str) -> bool:
    """O host da arte (``raw_host`` do ``yarl``, em minúsculas) está na lista FIXA da plataforma? Nunca lê ``COVER_HOSTS``."""
    rule = ART_HOSTS.get(platform)
    if rule is None or not host or host != host.lower() or host.endswith("."):
        return False
    if host in rule.exact:
        return True
    first, _, rest = host.partition(".")
    return bool(first) and rest in rule.suffixes


# ---------------------------------------------------------------------- nome e chaves


def cover_key_for(rgba_pixels: bytes) -> str:
    """Os 20 hex que nomeiam a capa (``plc_<chave>``): iguais em todas as aplicações do pool para os mesmos pixels."""
    return hashlib.sha256(RECIPE + rgba_pixels).hexdigest()[:COVER_KEY_LEN]


def is_cover_key(value: object) -> bool:
    return isinstance(value, str) and _COVER_KEY.fullmatch(value) is not None


def plc_name(key: str) -> str:
    if not is_cover_key(key):
        raise ValueError("cover_key inválida")
    return PLC_PREFIX + key


def is_plc_name(value: object) -> bool:
    """O nome é EXATAMENTE ``plc_`` + 20 hex minúsculos? Qualquer outro (estáticos, ``plc_X``) fica intocado."""
    return isinstance(value, str) and _PLC_NAME.fullmatch(value) is not None


def key_of(name: object) -> Optional[str]:
    return name[len(PLC_PREFIX) :] if is_plc_name(name) else None  # type: ignore[index]


def parse_block_target(text: object) -> Optional[str]:
    """A ``cover_key`` que o dono digitou: ``plc_<20 hex>`` ou só os 20 hex (espaços e maiúsculas tolerados)."""
    if not isinstance(text, str):
        return None
    value = text.strip().lower()
    if value.startswith(PLC_PREFIX):
        value = value[len(PLC_PREFIX) :]
    return value if is_cover_key(value) else None


_STATE_ID = re.compile(r"([1-9][0-9]{0,19}):[^:]+:[0-9a-f]{32}")


def _digest(text: str, size: int = 32) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:size]


def name_hash(name: str) -> str:
    """O nome da playlist (``casefold``) como hash: o estado da capa nunca guarda o texto do nome."""
    return _digest(name.casefold())


def url_hash(url: str) -> str:
    """A URL normalizada como hash: trocar a URL da playlist invalida a capa gravada."""
    return _digest(normalize_url(url))


def state_id(guild_id: int, scope: str, name: str) -> str:
    """O ``_id`` do documento em ``playlist_covers``: servidor, escopo e nome ``casefold`` (como hash)."""
    return f"{int(guild_id)}:{scope}:{name_hash(name)}"


def state_guild(value: object) -> Optional[int]:
    """O servidor do ``_id`` de ``state_id``, com a chave inteira conferida; ``None`` se não é uma."""
    match = _STATE_ID.fullmatch(value) if isinstance(value, str) else None
    return int(match[1]) if match else None


def snowflake_ms(emoji_id: int) -> int:
    """O instante de criação (ms Unix) embutido no id do Discord."""
    return (int(emoji_id) >> 22) + DISCORD_EPOCH_MS


# ---------------------------------------------------------------------- estado gravado


class CoverState(NamedTuple):
    """O estado de uma playlist: ``cover_key`` (ou ``None``), a URL da última busca e os instantes (s Unix)."""

    guild_id: int
    scope: str
    name_hash: str
    url_hash: str
    cover_key: Optional[str]
    checked_at: float
    fetched_at: float


def _is_time(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0


def state_from_doc(doc: object) -> Optional[CoverState]:
    """Documento gravado ruim vira ``None``; ``cover_key`` ruim vira ``None`` (a playlist cai na reserva)."""
    if not isinstance(doc, Mapping):
        return None
    gid, scope, nhash, uhash = doc.get("guild_id"), doc.get("scope"), doc.get("name_hash"), doc.get("url_hash")
    checked, fetched = doc.get("checked_at"), doc.get("fetched_at")
    if isinstance(gid, bool) or not isinstance(gid, int) or not _is_time(checked) or not _is_time(fetched):
        return None
    if not isinstance(scope, str) or not isinstance(nhash, str) or not isinstance(uhash, str):
        return None
    key = doc.get("cover_key")
    return CoverState(gid, scope, nhash, uhash, key if is_cover_key(key) else None, float(checked), float(fetched))  # type: ignore[arg-type]


def state_to_doc(state: CoverState) -> dict:
    return state._asdict()


def needs_fetch(state: Optional[CoverState], current_url_hash: str, now: float) -> bool:
    """Buscar a capa agora? Nunca mais de uma vez por hora por playlist: dentro da janela, a chave anterior continua valendo mesmo
    com a URL trocada (C9); depois dela, URL trocada, busca anterior sem capa (falha: nova tentativa) ou 7 dias desde a última conferência
    pedem nova busca. Link sem plataforma conhecida não custa nada: o classificador recusa antes de qualquer requisição."""
    if state is None:
        return True
    if now - state.fetched_at < REFRESH_MIN_S:
        return False
    return state.url_hash != current_url_hash or state.cover_key is None or now - state.checked_at >= RECHECK_AFTER_S


# ---------------------------------------------------------------------- escolha do emoji (§1.1)


def choose_emoji(cover: Optional[str], icon: Optional[str], platform_emoji: str, *, cover_over_icon: bool) -> str:
    """Capa deste bot > ``icon`` Unicode > emoji da plataforma; com ``cover_over_icon`` falso (D1), o ``icon`` vem antes da capa."""
    first, second = (cover, icon) if cover_over_icon else (icon, cover)
    return first or second or platform_emoji


# ---------------------------------------------------------------------- índice, despejo e coleta (IC5, IC6)


class IndexEntry(NamedTuple):
    emoji_id: int
    created_ms: int
    last_used_ms: int


def pick_evictions(index: Mapping[str, IndexEntry], live_keys: Iterable[str], needed: int, now_ms: int) -> list[str]:
    """Os nomes a despejar para abrir ``needed`` vagas: órfãos primeiro, depois o menor ``last_used``; nunca um criado há menos de 1 h."""
    if needed <= 0:
        return []
    live = set(live_keys)
    cooldown_ms = int(RECREATE_COOLDOWN_S * 1000)
    candidates = sorted(
        (key_of(name) in live, entry.last_used_ms, name)
        for name, entry in index.items()
        if is_plc_name(name) and now_ms - entry.created_ms >= cooldown_ms
    )
    return [name for _live, _used, name in candidates[:needed]]


class Listed(NamedTuple):
    """Um emoji da listagem recém-lida do app."""

    name: str
    emoji_id: int


def _old_enough(emoji_id: int, now: float) -> bool:
    return now * 1000 - snowflake_ms(emoji_id) >= RECREATE_COOLDOWN_S * 1000


def plan_collection(
    listing: Sequence[Listed],
    live_keys: Optional[frozenset[str]],
    unreferenced_since: Mapping[str, float],
    now: float,
    *,
    purge: bool,
    limit: int = GC_MAX_DELETES,
) -> list[Listed]:
    """O que o coletor apaga neste ciclo, a partir da listagem recém-lida.

    - Só nomes que casam EXATAMENTE ``^plc_[0-9a-f]{20}$``; estáticos e ``plc_X`` fora do padrão nunca entram.
    - ``purge`` (chave global desligada): todos os ``plc_*``, sem exigir órfão.
    - Senão, sem varredura completa (``live_keys`` ``None``) = nada; e só a chave sem referência há pelo menos ``GC_GRACE_S``, que não
      foi criada há menos de ``RECREATE_COOLDOWN_S``.
    - No máximo ``limit`` por ciclo."""
    if not purge and live_keys is None:
        return []
    chosen: list[Listed] = []
    for item in listing:
        key = key_of(item.name)
        if key is None:
            continue
        if not purge:
            since = unreferenced_since.get(key)
            if key in live_keys or since is None or now - since < GC_GRACE_S or not _old_enough(item.emoji_id, now):  # type: ignore[operator]
                continue
        chosen.append(item)
        if len(chosen) >= limit:
            break
    return chosen


def still_deletable(item: Listed, live_keys: frozenset[str], listed_ids: frozenset[int], now: float) -> bool:
    """A rechecagem imediatamente antes de cada delete (fora do expurgo): ainda sem referência, não recém-criado e ainda na listagem."""
    key = key_of(item.name)
    return key is not None and key not in live_keys and item.emoji_id in listed_ids and _old_enough(item.emoji_id, now)
