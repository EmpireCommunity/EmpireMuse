"""Os fatos que o disco da Jukebox C usa (``CardSpec``) lidos do player, mais as regras puras da barra em texto da opção C
(o segmento e o intervalo de atualização).

- ``build(player, settings)`` é síncrono, sem ``await`` e sem I/O: lê o player, o modo rádio pela cópia imutável
  ``JukeboxRadio.view(player)`` (nunca ``player.radio_mode``) e devolve o ``CardSpec`` já selado (``rules.card.seal``).
- **Call privada:** um ponto só, ``jukebox_panel.player_hides_or_unknown`` (falha fechada): oculta numa call privada (ou sem call conhecida),
  salvo com o player no chat de texto da própria call.
- **Texto de fora:** todo campo passa pelos construtores de ``rules.card`` (``external_text(markdown=False)`` no teto).
"""

from __future__ import annotations

import math
from typing import Any, NamedTuple, Optional

from empiremuse.rules.card import CardSpec, CardState, make_radio, make_track, motion_allowed, seal
from empiremuse.rules.skins import disc_motion_on
from empiremuse.utils.jukebox_panel import player_hides_or_unknown
from empiremuse.utils.music.cover_fetch import cover_url

# Barra em texto do embed (opção C das respostas do Alicerce): N = 15 s, 12 segmentos, edição só quando o segmento muda.
TEXT_BAR_SEGMENTS = 12
TEXT_BAR_MIN_INTERVAL_S = 15
TEXT_BAR_PLAYERS_PER_SECOND = 5  # players tocando no bot por segundo de intervalo, acima do mínimo

AUTHOR_MAX = 256  # autor do embed


class CardSettings(NamedTuple):
    """O que vem da configuração, não do player: o valor gravado da animação do disco (``None`` = ligada)."""

    disc_motion: object = None


# ---------------------------------------------------------------------- montagem


def _radio_view(player: Any) -> Any:
    jukebox = getattr(getattr(getattr(getattr(player, "bot", None), "pool", None), "radio", None), "jukebox", None)
    return jukebox.view(player) if jukebox is not None else None


def _seconds(ms: object) -> Optional[int]:
    if isinstance(ms, bool) or not isinstance(ms, int | float) or not math.isfinite(ms) or ms < 0:
        return None
    return int(ms // 1000)


def _state(player: Any, view: Any) -> CardState:
    if view is not None:
        return CardState.RADIO_LIVE if view.on_air else CardState.RADIO_RETRY
    current = getattr(player, "current", None)
    if current is None:
        return CardState.IDLE
    if getattr(player, "paused", False):
        return CardState.PAUSED
    return CardState.STREAM if current.is_stream else CardState.PLAYING


def _cover(current: Any) -> Optional[str]:
    if current is None:
        return None  # modo rádio e ocioso: o rótulo é o logo, nunca uma busca
    url = cover_url(getattr(current, "thumb", None))
    return str(url) if url is not None else None


def build(player: Any, settings: CardSettings) -> CardSpec:
    """O ``CardSpec`` do player agora: síncrono, sem I/O."""
    view = _radio_view(player)
    state = _state(player, view)
    current = getattr(player, "current", None) if view is None else None
    spec = CardSpec(
        state=state,
        hidden=player_hides_or_unknown(player),
        track=make_track(title=current.single_title) if current is not None else None,
        cover=_cover(current),
        radio=make_radio(name=view.name, logo_key=view.uuid or None) if view is not None else None,
        motion=motion_allowed(disc_motion_on(settings.disc_motion), state),
    )
    return seal(spec)


# ---------------------------------------------------------------------- texto que acompanha a imagem


def text_bar_segment(position_ms: object, duration_ms: object) -> Optional[int]:
    """Quantos dos ``TEXT_BAR_SEGMENTS`` segmentos estão cheios (0 a 12). ``None`` = sem barra (transmissão ou duração
    desconhecida). É só a posição da barra: as skins em texto mostram também o decorrido em ``m:ss`` (arredondado a cada 5 s: é a precisão
    do texto, não a frequência), então editam a cada ciclo do atualizador (``text_bar_interval_s``), não só quando este número muda."""
    position, duration = _seconds(position_ms), _seconds(duration_ms)
    if position is None or not duration:
        return None
    return min(TEXT_BAR_SEGMENTS, position * TEXT_BAR_SEGMENTS // duration)


def text_bar_interval_s(playing_on_bot: object) -> int:
    """O intervalo da barra em texto: 15 s, crescendo com os players tocando no mesmo bot (``max(15, n / 5)``)."""
    count = playing_on_bot if isinstance(playing_on_bot, int) and not isinstance(playing_on_bot, bool) else 0
    return max(TEXT_BAR_MIN_INTERVAL_S, math.ceil(max(0, count) / TEXT_BAR_PLAYERS_PER_SECOND))
