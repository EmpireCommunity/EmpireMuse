"""Regras puras da retenção dos dados de um servidor: o prazo, a marca de saída, o que decidir e as leituras exatas das chaves.

Só biblioteca padrão e sem I/O: o relógio entra por parâmetro. Quem varre e apaga é ``empiremuse/utils/guild_retention.py``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from enum import StrEnum
from typing import Any, Optional

from empiremuse.rules.radio import radio_id, split_radio_id

DEFAULT_DAYS, MIN_DAYS, MAX_DAYS = 90, 30, 365
MS_PER_DAY = 24 * 60 * 60 * 1000
FIRST_MARK_MS = 1_798_761_600_000  # 2027-01-01 UTC: nenhuma marca é de antes; a mais velha é um valor estragado
MAX_PER_SWEEP = 20

_GUILD_KEY = re.compile(r"[1-9][0-9]{0,19}")


def parse_days(raw: object) -> Optional[int]:
    """Os dias, presos entre ``MIN_DAYS`` e ``MAX_DAYS``; ``None`` se não é um número inteiro."""
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return None
    try:
        return min(max(int(raw), MIN_DAYS), MAX_DAYS)
    except ValueError:
        return None


def parse_erase(raw: object) -> Optional[bool]:
    """``True`` só para ``true``; ``None`` se não dá para ler."""
    if isinstance(raw, bool):
        return raw
    return {"true": True, "false": False}.get(raw.strip().lower()) if isinstance(raw, str) else None


def guild_key(value: object) -> Optional[int]:
    """O servidor de uma chave que é só o id dele, no texto exato (``01``, vazio e número solto não valem)."""
    return int(value) if isinstance(value, str) and _GUILD_KEY.fullmatch(value) else None


def _pair(value: object) -> Optional[tuple[int, int]]:
    pair = split_radio_id(value)
    return pair if pair is not None and 0 not in pair and radio_id(*pair) == value else None


def radio_guild(value: object) -> Optional[int]:
    """O servidor de ``<bot>:<servidor>``, a chave inteira conferida."""
    return pair[1] if (pair := _pair(value)) is not None else None


def favorite_guild(value: object) -> Optional[int]:
    """O servidor de ``<servidor>:<membro>``, a chave inteira conferida."""
    return pair[0] if (pair := _pair(value)) is not None else None


def bot_ids(ids: Iterable[int]) -> list[str]:
    """Os bots do pool como a marca os guarda."""
    return [str(i) for i in sorted(ids)]


class Step(StrEnum):
    KEEP = "keep"  # nada a fazer, ou sem como saber
    CLEAR = "clear"  # há um bot lá: a marca sai
    MARK = "mark"  # a contagem começa (ou recomeça) agora
    WAIT = "wait"
    DUE = "due"


def decide(
    present: Optional[bool], mark: Optional[Mapping[str, Any]], *, bots: Sequence[str], now_ms: int, days: int
) -> Step:
    """``present`` é a resposta de ``pool_in_guild``: só ``False`` prova a ausência. Marca sem nenhum bot em comum com ``bots`` (outro
    pool) ou com uma data que não pode ser (futura, texto, ausente, velha demais) recomeça agora: na dúvida o prazo aumenta."""
    if present is None:
        return Step.KEEP
    if present:
        return Step.KEEP if mark is None else Step.CLEAR
    seen = mark.get("bots") if mark is not None else None
    same_pool = isinstance(seen, list) and any(bot in seen for bot in bots)
    left_at = mark.get("left_at") if mark is not None and same_pool else None
    if isinstance(left_at, bool) or not isinstance(left_at, int) or not FIRST_MARK_MS <= left_at <= now_ms:
        return Step.MARK
    return Step.DUE if now_ms - left_at >= days * MS_PER_DAY else Step.WAIT


def plan_batch(due: Sequence[int], stored: int) -> Sequence[int]:
    """Os servidores desta volta, no máximo ``MAX_PER_SWEEP``. Vazio se os vencidos passam disso e de metade dos ``stored`` (os que têm
    dados): parece engano, e nada é apagado."""
    return () if len(due) > MAX_PER_SWEEP and len(due) * 2 > stored else due[:MAX_PER_SWEEP]
