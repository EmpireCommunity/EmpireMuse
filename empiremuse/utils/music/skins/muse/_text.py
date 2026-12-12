"""As peças de texto das skins do EmpireMuse (as de texto e o embed que acompanha as de imagem). Sem I/O, síncrono.

- **Texto de fora** (faixa, artista, álbum, playlist, nome de membro, estação): sai por ``external_text`` (markdown escapado,
  sem link nem menção); o nome e o título ICY da rádio já vêm guardados escapados e saem por ``stored_text`` (via
  ``jukebox_ui``). A única menção é a de quem pediu, ``<@id>`` montado aqui de um id numérico.
- **Call privada:** a regra de todas as skins (``jukebox_panel.player_hides_or_unknown``, falha fechada, como o ``card_facts``): numa call
  privada, ou sem call conhecida, oculta faixa, capa, call, quem pediu, títulos da fila e a rádio, salvo com o player no
  chat de texto da própria call.
- **Nada que muda sozinho entre duas leituras:** todo horário ``<t:…>`` sai arredondado em ``TIME_QUANTUM_S``, para o
  ``payload_key`` do ``_np_data`` não editar a mensagem só pelo relógio (a barra em texto anda a cada 15 s).
"""

from __future__ import annotations

import itertools
import re
from typing import Any, Callable, NamedTuple, Optional

from empiremuse.rules.jukebox_panel import last_action_of
from empiremuse.rules.text import external_text
from empiremuse.utils.jukebox_panel import player_hides_or_unknown, player_voice_channel
from empiremuse.utils.music.app_emojis import emoji as app_emoji
from empiremuse.utils.music.converters import md_url
from empiremuse.utils.music.jukebox_ui import server_station_md, station_md

TIME_QUANTUM_S = 5
TITLE_MAX = 120
ARTISTS_MAX = 120
ORIGIN_MAX = 80
NAME_MAX = 60
# Uma linha da fila numa linha só no desktop: a largura em caracteres visíveis (o ``<t:R>`` conta ``ROW_TIME_WIDTH``).
EMBED_ROW_WIDTH = 60  # a descrição do embed da Jukebox Texto (cerca de 480 px)
EMBED_ROW_MIN_TITLE = 16  # com quem pediu e o horário, o título de 24 não caberia nos 60
ROW_TIME_WIDTH = 14  # "em 25 segundos"
ROW_MIN_TITLE = 24
ROW_ARTIST_MAX = 24
ROW_NAME_MAX = 14
ROW_PART_MIN = 4  # menos que isto do artista ou de quem pediu não diz nada: a parte sai da linha
ROW_NUMBER_WIDTH = 3  # "01 "
ROW_SEPARATOR_WIDTH = 3  # " · "
ICY_MAX = 120
COUNTRY_MAX = 8
MINI_QUEUE_ITEMS = 3
STATIC_QUEUE_ITEMS = 8
TEXT_BAR_CELLS = 12
BAR_FULL, BAR_HEAD, BAR_EMPTY = "▰", "●", "▱"  # os emojis pb_* da spec ainda não existem no kit (desvio, ver relatório)

_ESCAPED = re.compile(r"\\(.)")
_VISIBLE_UNIT = re.compile(r"\\.|.", re.DOTALL)  # um caractere que aparece, com a barra do escape dele

Tr = Callable[..., str]


class Context(NamedTuple):
    """O que as skins leem do player uma vez por ``load``: privacidade, modo rádio (R), estação (S) e o horário."""

    hidden: bool
    radio: Any  # ``RadioView`` ou ``None`` (sempre ``None`` em call privada)
    station: Any  # ``StationView`` ou ``None`` (sempre ``None`` em call privada)
    now: float


def _jukebox(player: Any) -> Any:
    return getattr(getattr(getattr(getattr(player, "bot", None), "pool", None), "radio", None), "jukebox", None)


def voice_channel(player: Any) -> Any:
    return player_voice_channel(player)


def is_hidden(player: Any) -> bool:
    return player_hides_or_unknown(player)


def context(player: Any, now: float) -> Context:
    hidden = is_hidden(player)
    jukebox = _jukebox(player)
    if hidden or jukebox is None:
        return Context(hidden, None, None, now)
    radio = jukebox.view(player)
    read_station = getattr(jukebox, "station_view", None)
    station = read_station(player) if radio is None and read_station is not None else None
    return Context(hidden, radio, station, now)


def clock(milliseconds: float) -> str:
    """O tempo como se lê num player: ``m:ss`` e, a partir de 1 hora, ``h:mm:ss`` (nunca ``03:29``)."""
    minutes, seconds = divmod(max(0, int(milliseconds / 1000)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def elapsed_ms(player: Any) -> int:
    """O decorrido arredondado para baixo em ``TIME_QUANTUM_S``: duas leituras no mesmo passo dão o mesmo texto (o
    ``payload_key`` do ``_np_data`` não edita a mensagem só pelo relógio)."""
    step = TIME_QUANTUM_S * 1000
    return int(player.position // step * step)


def stamp(seconds: float) -> int:
    """Um horário para ``<t:…>``, arredondado: duas leituras seguidas dão o mesmo texto."""
    return int(round(seconds / TIME_QUANTUM_S) * TIME_QUANTUM_S)


def relative(seconds: float) -> str:
    return f"<t:{stamp(seconds)}:R>"


# ---------------------------------------------------------------------- faixa


def track_end(player: Any, now: float) -> Optional[float]:
    """Quando a faixa atual termina; ``None`` em transmissão, pausa ou sem faixa."""
    current = player.current
    if current is None or current.is_stream or player.paused:
        return None
    return now + max(0, current.duration - player.position) / 1000


def queue_end(player: Any, now: float) -> Optional[float]:
    """Quando a fila termina (como as Clássicas: nada com repetir, rádio, pausa, fila vazia ou transmissão na fila)."""
    end = track_end(player, now)
    if end is None or not player.queue or player.loop or player.keep_connected:
        return None
    if any(t.is_stream for t in player.queue):  # uma transmissão não tem fim: a fila também não
        return None
    return end + sum(t.duration for t in player.queue) / 1000


def track_url(track: Any) -> Optional[str]:
    return md_url(track.uri or track.search_uri)


def member_name(player: Any, member_id: object) -> str:
    if not str(member_id).isdigit():
        return ""
    member = player.guild.get_member(int(str(member_id)))
    return external_text(member.display_name, NAME_MAX) if member is not None else ""


def by_bot(player: Any, track: Any) -> bool:
    """Faixa posta pelo próprio bot (autoplay, Last.fm): não tem "pedida por @bot", é recomendação."""
    if getattr(track, "autoplay", False):
        return True
    who = str(getattr(track, "requester", ""))
    if not who.isdigit():
        return False
    member = player.guild.get_member(int(who))
    return bool(member is not None and getattr(member, "bot", False))


def mention(member_id: object) -> str:
    return f"<@{int(str(member_id))}>" if str(member_id).isdigit() else ""


def title_md(track: Any) -> str:
    return external_text(track.single_title, TITLE_MAX) or "—"


def artists_md(track: Any) -> str:
    return external_text(track.authors_string, ARTISTS_MAX)


def origin_md(track: Any) -> str:
    return external_text(track.album_name or "", ORIGIN_MAX)


def playlist_md(track: Any) -> str:
    return external_text(track.playlist_name or "", ORIGIN_MAX)


def from_station(ctx: Context) -> bool:
    return ctx.station is not None and bool(ctx.station.playing)


def requested_line(player: Any, ctx: Context, tr: Tr) -> str:
    """ "pedida por @Alex", "Recomendada" ou "da estação {nome}"; vazio em call privada."""
    current = player.current
    if ctx.hidden or current is None:
        return ""
    if from_station(ctx):
        return tr("jbx.from_station", nome=server_station_md(ctx.station.name))
    if by_bot(player, current):
        return tr("jbx.recommended")
    who = mention(current.requester)
    return tr("jbx.text.requested", mention=who) if who else ""


# ---------------------------------------------------------------------- barra em texto


def text_bar(segment: Optional[int]) -> str:
    """12 células: cheias até ``segment``, a cabeça e as vazias. ``None`` = sem barra (transmissão)."""
    if segment is None:
        return ""
    filled = max(0, min(TEXT_BAR_CELLS, int(segment)))
    if filled >= TEXT_BAR_CELLS:
        return BAR_FULL * TEXT_BAR_CELLS
    return BAR_FULL * filled + BAR_HEAD + BAR_EMPTY * (TEXT_BAR_CELLS - filled - 1)


def bar_segment(player: Any) -> Optional[int]:
    from empiremuse.utils.music.card_facts import text_bar_segment  # do S5 do Malho (fonte única do segmento)

    current = player.current
    if current is None or current.is_stream:
        return None
    return text_bar_segment(player.position, current.duration)


# ---------------------------------------------------------------------- chips e estado


def chips(player: Any, ctx: Context, tr: Tr) -> list[str]:
    """Um chip por estado ligado e sempre o volume: o emoji do kit FORA e a palavra em código inline (spec §2B.1)."""
    bot = player.bot
    out: list[str] = []
    left = player.current.track_loops if player.current is not None else 0
    if left:
        out.append(f"{app_emoji(bot, 'repeat')} `{tr('jbx.repeat.track', n=left)}`")
    elif player.loop == "current":
        out.append(f"{app_emoji(bot, 'repeat')} `{tr('jbx.repeat.track_on')}`")
    elif player.loop == "queue":
        out.append(f"{app_emoji(bot, 'repeat_all')} `{tr('jbx.repeat.queue')}`")
    flags = (
        (player.autoplay, "refresh", "jbx.chip.autoplay"),
        (player.nightcore, "sound_spectrum", "jbx.chip.nightcore"),
        (player.keep_connected, "headset", "jbx.chip.always_on"),
        (player.restrict_mode, "lock", "jbx.chip.restricted"),
    )
    out.extend(f"{app_emoji(bot, emoji)} `{tr(key)}`" for on, emoji, key in flags if on is True)
    if ctx.station is not None:
        name = external_text(ctx.station.name, NAME_MAX, markdown=False).replace("`", "'")
        out.append(f"📻 `{tr('jbx.chip.station', nome=name)}`")
    vote = getattr(ctx.radio, "vote", None)
    if vote is not None:
        out.append(f"🗳 `{tr('jbx.vote', votos=vote.votes, quorum=vote.needed)}`")
    out.append(f"{app_emoji(bot, 'volume')} `{player.volume}`")
    return out


def state_key(player: Any, ctx: Context) -> str:
    if ctx.radio is not None:
        return "jbx.state.radio" if ctx.radio.on_air else "jbx.state.reconnecting"
    if player.paused:
        return "jbx.state.paused"
    if ctx.station is not None:
        return "jbx.state.station"
    return "jbx.state.playing"


def author_text(player: Any, ctx: Context, tr: Tr) -> str:
    """ "TOCANDO · Muse 2 · Lounge"; em call privada sem o nome da call."""
    parts = [tr(state_key(player, ctx)).upper(), external_text(player.guild.me.display_name, NAME_MAX, markdown=False)]
    voice = voice_channel(player)
    if not ctx.hidden and voice is not None:
        parts.append(external_text(voice.name, NAME_MAX, markdown=False))
    return " · ".join(p for p in parts if p)


def radio_lines(ctx: Context, tr: Tr) -> list[str]:
    """R: o título ICY, o país e "entrou no ar há…"; reconectando: "Tentativa n de 3" e a próxima em ``<t:R>``."""
    radio = ctx.radio
    lines = []
    if radio.title:
        lines.append(f"**{external_text(radio.title, ICY_MAX)}**")
    if radio.country:
        lines.append(f"-# {station_md(radio.country)}")
    if radio.on_air:
        lines.append(tr("jbx.radio.since", t=relative(radio.since)))
    else:
        retry = f" · {relative(radio.retry_at)}" if radio.retry_at else ""
        lines.append(f"{tr('jbx.retry', n=radio.attempt)}{retry}")
    return lines


def radio_title(ctx: Context) -> str:
    return station_md(ctx.radio.name)


# ---------------------------------------------------------------------- fila


def queue_items(player: Any) -> tuple[str, list[Any]]:
    """("queue" | "recommended" | "", faixas): a fila, senão as recomendadas do autoplay."""
    if player.queue:
        return "queue", list(player.queue)
    if player.autoplay and player.queue_autoplay:
        return "recommended", list(player.queue_autoplay)
    return "", []


def _visible(text: str) -> int:
    """Quantos caracteres aparecem: a barra do escape não conta, a barra do próprio texto (``\\\\``) conta uma vez."""
    return len(_ESCAPED.sub(r"\1", text))


def _clip(text: str, limit: int) -> str:
    """Corta um texto já escapado em ``limit`` caracteres visíveis, sem deixar uma barra solta no corte."""
    if _visible(text) <= limit:
        return text
    return "".join(_VISIBLE_UNIT.findall(text)[: max(limit - 1, 0)]).rstrip(" ") + "…"


def _share_row(artist: str, who: str, room: int) -> tuple[str, str]:
    """O artista e quem pediu em ``room`` caracteres visíveis, com os separadores. Quem é curto cede a sobra ao outro; quando
    nem ``ROW_PART_MIN`` cabe para cada um, o artista sai antes de quem pediu."""
    if artist and who:
        free = room - 2 * ROW_SEPARATOR_WIDTH
        half = free // 2
        if half >= ROW_PART_MIN:
            artist = _clip(artist, max(half, free - _visible(who)))
            return artist, _clip(who, max(half, free - _visible(artist)))
        artist = ""
    free = room - ROW_SEPARATOR_WIDTH
    if free < ROW_PART_MIN:
        return "", ""
    return _clip(artist, free), _clip(who, free)


def queue_row(
    player: Any, n: int, track: Any, start: Optional[float], *, width: int, min_title: int = ROW_MIN_TITLE
) -> str:
    """Uma linha da fila em ``width`` caracteres visíveis: o artista sai quando o título já começa com ele ("Dua Lipa -
    Levitating"); o artista e quem pediu são cortados para o título ter ``min_title`` (ou inteiro, se for menor) e o título
    fica com o que sobra. A duração e o horário relativo nunca são cortados."""
    length = "🔴" if track.is_stream else clock(track.duration)
    artist = external_text(track.authors_string, ROW_ARTIST_MAX)
    plain_title = external_text(track.single_title, TITLE_MAX, markdown=False).casefold()
    plain_artist = external_text(track.authors_string, TITLE_MAX, markdown=False).casefold()
    if plain_artist and plain_title.startswith(plain_artist):
        artist = ""
    who = "" if by_bot(player, track) else _clip(member_name(player, track.requester), ROW_NAME_MAX)
    room = width - ROW_NUMBER_WIDTH - ROW_SEPARATOR_WIDTH - len(length)
    if start is not None:
        room -= ROW_SEPARATOR_WIDTH + ROW_TIME_WIDTH
    title = title_md(track)
    artist, who = _share_row(artist, who, room - min(min_title, _visible(title)))
    room -= sum(ROW_SEPARATOR_WIDTH + _visible(part) for part in (artist, who) if part)
    title = _clip(title, room)  # a mesma conta da reserva: o escape do markdown não gasta espaço
    when = relative(start) if start is not None else ""
    return f"`{n:02d}` " + " · ".join(part for part in (f"**{title}**", artist, length, who, when) if part)


def queue_block(player: Any, ctx: Context, tr: Tr, *, limit: int) -> list[str]:
    """ "### A seguir · n", o fim da fila, os itens (no canal da Jukebox, com o início em ``<t:R>``) e "Depois: estação".
    Em call privada, só a contagem."""
    kind, tracks = queue_items(player)
    if not tracks:
        return [f"-# {tr('jbx.then_station', nome=server_station_md(ctx.station.name))}"] if ctx.station else []
    if ctx.hidden:
        return [f"-# {tr('jbx.hidden_queue', count=len(tracks))}"]
    head = tr("jbx.up_next", n=len(tracks)) if kind == "queue" else tr("jbx.recommended_list")
    lines = [f"### {head}"]
    if (end := queue_end(player, ctx.now)) is not None:
        lines.append(f"-# {tr('jbx.text.queue_ends', t=relative(end))}")
    # repetindo a faixa atual (sempre ou algumas vezes), a próxima não começa quando a atual termina: sem horário previsto
    repeating = player.loop == "current" or getattr(player.current, "track_loops", 0) > 0
    start = track_end(player, ctx.now) if player.static and not repeating else None
    for n, track in enumerate(itertools.islice(tracks, limit), start=1):
        lines.append(queue_row(player, n, track, start, width=EMBED_ROW_WIDTH, min_title=EMBED_ROW_MIN_TITLE))
        if start is not None:
            start = None if track.is_stream else start + track.duration / 1000
    if len(tracks) > limit:
        lines.append(f"-# {tr('jbx.and_more', n=len(tracks) - limit)}")
    if ctx.station is not None:
        lines.append(f"-# {tr('jbx.then_station', nome=server_station_md(ctx.station.name))}")
    return lines


def queue_limit(player: Any) -> int:
    """8 no canal da Jukebox; 3 na mini-fila do modo normal; 0 com a mini-fila desligada."""
    if player.static:
        return STATIC_QUEUE_ITEMS
    return MINI_QUEUE_ITEMS if player.mini_queue_enabled else 0


# ---------------------------------------------------------------------- rodapé e última ação


def last_action(player: Any, ctx: Context) -> str:
    """A última ação ("> Alex pulou a música"): texto montado pelo próprio bot, como nas Clássicas. Nada em call privada
    (a mesma regra do painel, ``last_action_of``): o registro pode trazer o título e o link da faixa."""
    text = last_action_of([(ctx.hidden, player.command_log)])
    if not text:
        return ""
    return f"> {player.command_log_emoji} {text}".rstrip()
