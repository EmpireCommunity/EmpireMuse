"""Votação de quem ouve para terminar a música atual (pular, voltar ou parar): quem vota, quantos votos faltam e quando passa.

Regra pura: quem chama lê a call e a faixa e guarda o ``SongVotes`` devolvido. Metade dos que podem votar, para cima e sem teto. Cada
ação tem a própria contagem e só passa a própria ação. Os votos são de UMA faixa (``track_id``): outra faixa começa do zero. Quem
deixa de poder votar perde o voto, que não volta com a pessoa.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from enum import StrEnum
from typing import NamedTuple


class Action(StrEnum):
    SKIP = "skip"
    BACK = "back"
    STOP = "stop"


class Listener(NamedTuple):
    """Uma pessoa (nunca um bot) na call do bot agora."""

    user_id: int
    deafened: bool


class Ballot(NamedTuple):
    action: Action
    user_id: int


class SongVotes(NamedTuple):
    """Os votos da faixa ``track_id``. ``closed``: uma votação já passou e a faixa está terminando; nenhum voto novo conta."""

    track_id: str = ""
    ballots: frozenset[Ballot] = frozenset()
    closed: bool = False


class Tally(NamedTuple):
    given: int
    needed: int
    passed: bool


class Cast(NamedTuple):
    """O resultado de um voto. ``votes`` é o estado a guardar, inclusive quando o voto não contou."""

    votes: SongVotes
    given: int
    needed: int
    passed: bool = False
    allowed: bool = True
    repeated: bool = False
    over: bool = False


def votes_needed(eligible: int) -> int:
    return max(1, math.ceil(eligible / 2))


def eligible_voters(listeners: Iterable[Listener]) -> frozenset[int]:
    """Quem está com o áudio ligado; se a call inteira está ensurdecida, todos (quem está sozinho sempre decide)."""
    people = list(listeners)
    hearing = frozenset(person.user_id for person in people if not person.deafened)
    return hearing or frozenset(person.user_id for person in people)


def recount(votes: SongVotes, track_id: str, eligible: frozenset[int]) -> SongVotes:
    """Os votos que ainda valem para a faixa de agora."""
    if votes.track_id != track_id:
        return SongVotes(track_id)
    return votes._replace(ballots=frozenset(ballot for ballot in votes.ballots if ballot.user_id in eligible))


def drop(votes: SongVotes, voter: int) -> SongVotes:
    """Os votos sem o de ``voter``."""
    return votes._replace(ballots=frozenset(ballot for ballot in votes.ballots if ballot.user_id != voter))


def tally(votes: SongVotes, action: Action, eligible: frozenset[int]) -> Tally:
    given = sum(ballot.action == action and ballot.user_id in eligible for ballot in votes.ballots)
    needed = votes_needed(len(eligible))
    return Tally(given, needed, passed=not votes.closed and given >= needed)


def close(votes: SongVotes) -> SongVotes:
    return votes._replace(closed=True)


def reopen(votes: SongVotes) -> SongVotes:
    """A votação passou, mas a ação não pôde ser feita: os votos continuam valendo para a mesma faixa."""
    return votes._replace(closed=False)


def cast(votes: SongVotes, track_id: str, action: Action, voter: int, eligible: frozenset[int]) -> Cast:
    """Conta o voto de ``voter``. Se passou, o estado devolvido já vem fechado: quem chama executa a ação uma vez."""
    current = recount(votes, track_id, eligible)
    ballot = Ballot(action, voter)
    if current.closed or voter not in eligible:
        before = tally(current, action, eligible)
        return Cast(current, before.given, before.needed, allowed=voter in eligible, over=current.closed)
    repeated = ballot in current.ballots
    updated = current._replace(ballots=current.ballots | {ballot})
    result = tally(updated, action, eligible)
    return Cast(close(updated) if result.passed else updated, *result, repeated=repeated)
