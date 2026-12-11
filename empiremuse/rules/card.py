"""Os fatos que o disco da Jukebox C usa (``CardSpec``) e a regra pura da animação dele.

É um modelo de FATOS, só com o que o disco e o texto alternativo dele leem: o estado, a call privada, o título da faixa, a
capa, o nome e o logo da rádio e a animação. Tudo é ``NamedTuple`` imutável e comparável por ``==`` (a montagem compara dois
``CardSpec`` para descartar um disco feito com fatos velhos), só com ``str``, ``bool`` e ``None``.

- Texto de fora entra só pelos construtores (``make_track``, ``make_radio``), que passam tudo por
  ``external_text(..., markdown=False)`` já no teto do campo.
- ``seal`` aplica a invariante de privacidade antes de o ``CardSpec`` sair de quem o monta.
- O ``CardSpec`` carrega a URL da capa: nunca vai a log, métrica nem mensagem.
"""

from __future__ import annotations

from enum import StrEnum
from typing import NamedTuple

from empiremuse.rules.text import external_text

RENDER_VERSION = 1  # sobe quando o desenho muda: invalida o cache de quadros num deploy

# Tetos de texto, em unidades UTF-16 do ``external_text``.
TITLE_MAX = 120
STATION_MAX = 80

# Formato e degradação (os números do orçamento vivem aqui por serem regra pura; ``utils/render/budget.py`` os reexporta).
DEGRADE_AT = 3  # renders esperando a vaga a partir dos quais sai o PNG


class CardState(StrEnum):
    PLAYING = "playing"
    PAUSED = "paused"
    STREAM = "stream"
    RADIO_LIVE = "radio_live"
    RADIO_RETRY = "radio_retry"
    IDLE = "idle"


class CardTrack(NamedTuple):
    title: str  # o texto alternativo do disco


class CardRadio(NamedTuple):
    """O nome e a chave do logo da ``RadioView`` (contrato J §1.5.1), sem favicon: o logo é só o PNG do ``LogoService``."""

    name: str
    logo_key: str | None


class CardSpec(NamedTuple):
    state: CardState
    hidden: bool  # call privada
    track: CardTrack | None
    cover: str | None  # URL exata pós-yarl; None em call privada, no modo R e ocioso
    radio: CardRadio | None
    motion: bool  # a animação é permitida (``motion_allowed``)


# ------------------------------------------------------------------------------------------------------------- texto


def card_text(value: object, limit: int) -> str:
    """Texto de fora pronto para a imagem: o ``external_text`` sem escape de markdown (a imagem não interpreta markdown)."""
    return external_text(value, limit, markdown=False)


def make_track(*, title: object) -> CardTrack:
    return CardTrack(title=card_text(title, TITLE_MAX))


def make_radio(*, name: object, logo_key: str | None = None) -> CardRadio:
    return CardRadio(name=card_text(name, STATION_MAX), logo_key=logo_key or None)


# ---------------------------------------------------------------------------------------------------------- invariantes


def seal(spec: CardSpec) -> CardSpec:
    """A invariante que nenhuma skin decide: numa call privada, nada do que toca (título, capa) nem a rádio."""
    if spec.hidden:
        return spec._replace(track=None, cover=None, radio=None)
    return spec


# ------------------------------------------------------------------------------------------------------ formato e anexo


def motion_allowed(disc_motion: bool | None, state: CardState) -> bool:
    """A animação do disco: a configuração do servidor (``None`` = ligada) e o estado tocando (faixa ou transmissão)."""
    return disc_motion is not False and state in (CardState.PLAYING, CardState.STREAM)
