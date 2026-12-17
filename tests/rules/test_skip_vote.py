"""Votação de quem ouve (pular, voltar e parar): metade da call para cima, sem teto, uma contagem por ação e por música. Regra pura."""

import pytest

from empiremuse.rules.skip_vote import Action, Listener, SongVotes, cast, eligible_voters, recount, tally, votes_needed

SONG = "faixa-1"


def hearing(*ids):
    return eligible_voters(Listener(i, deafened=False) for i in ids)


def vote(votes, voter, eligible, *, action=Action.SKIP, song=SONG):
    return cast(votes, song, action, voter, eligible)


@pytest.mark.critical
@pytest.mark.parametrize(
    ("people", "needed"), [(0, 1), (1, 1), (2, 1), (3, 2), (4, 2), (5, 3), (6, 3), (7, 4), (20, 10)]
)
def test_half_of_the_call_rounded_up_without_a_cap(people, needed):
    assert votes_needed(people) == needed


@pytest.mark.critical
@pytest.mark.parametrize("people", range(1, 7))
def test_the_vote_passes_exactly_at_the_needed_count(people):
    eligible = hearing(*range(people))
    votes, passed = SongVotes(), []
    for voter in range(votes_needed(people)):
        result = vote(votes, voter, eligible)
        votes = result.votes
        passed.append(result.passed)
    assert passed == [False] * (votes_needed(people) - 1) + [True]


@pytest.mark.critical
@pytest.mark.parametrize(
    ("listeners", "expected"),
    [
        ([(1, False), (2, True)], {1}),  # quem ensurdeceu não vota enquanto alguém ouve
        ([(1, True), (2, True)], {1, 2}),  # todos ensurdecidos: todos votam
        ([(1, True)], {1}),  # sozinho e ensurdecido
        ([], set()),
    ],
)
def test_who_may_vote(listeners, expected):
    assert eligible_voters(Listener(*item) for item in listeners) == expected


@pytest.mark.critical
def test_a_vote_from_someone_who_may_not_vote_is_not_counted():
    result = vote(SongVotes(), 9, hearing(1, 2, 3))
    assert not result.allowed and not result.passed and result.given == 0 and not result.votes.ballots


@pytest.mark.critical
def test_one_vote_per_person_and_the_repeated_one_says_so():
    eligible = hearing(1, 2, 3)
    first = vote(SongVotes(), 1, eligible)
    again = vote(first.votes, 1, eligible)
    assert (first.repeated, again.repeated, again.given, again.passed) == (False, True, 1, False)


@pytest.mark.critical
def test_a_lost_vote_does_not_come_back_with_the_person():
    votes = vote(SongVotes(), 1, hearing(1, 2, 3)).votes
    votes = recount(votes, SONG, hearing(2, 3))  # saiu ou ensurdeceu
    votes = recount(votes, SONG, hearing(1, 2, 3))
    assert tally(votes, Action.SKIP, hearing(1, 2, 3)).given == 0


@pytest.mark.critical
def test_a_leave_can_make_the_remaining_votes_enough_but_zero_votes_never_pass():
    votes = vote(SongVotes(), 1, hearing(1, 2, 3)).votes
    smaller = hearing(1, 2)
    assert tally(recount(votes, SONG, smaller), Action.SKIP, smaller).passed
    for eligible in (hearing(2), hearing()):
        assert not tally(recount(votes, SONG, eligible), Action.SKIP, eligible).passed


@pytest.mark.critical
def test_the_three_counts_are_separate():
    eligible = hearing(1, 2, 3, 4)
    votes = SongVotes()
    for voter, action in ((1, Action.SKIP), (2, Action.STOP), (3, Action.BACK), (1, Action.STOP)):
        result = vote(votes, voter, eligible, action=action)
        votes = result.votes
    assert result.passed  # 2 de 4 em "parar"
    assert [tally(votes, action, eligible).given for action in (Action.SKIP, Action.BACK, Action.STOP)] == [1, 1, 2]
    assert not tally(votes, Action.SKIP, eligible).passed


@pytest.mark.critical
def test_votes_belong_to_one_song():
    votes = vote(SongVotes(), 1, hearing(1, 2, 3)).votes
    result = vote(votes, 2, hearing(1, 2, 3), song="faixa-2")
    assert (result.given, result.passed) == (1, False)


@pytest.mark.critical
def test_after_passing_the_song_takes_no_more_votes():
    """Entre passar e a música terminar há espera: outro voto nesse meio não pode pular a música seguinte."""
    eligible = hearing(1, 2)
    passed = vote(SongVotes(), 1, eligible)
    late = vote(passed.votes, 2, eligible)
    assert passed.passed and late.over and not late.passed
    assert not tally(recount(passed.votes, SONG, eligible), Action.SKIP, eligible).passed
