"""Retenção dos dados de um servidor (T-1253): as decisões e a leitura exata das chaves."""

import pytest

from empiremuse.rules.guild_retention import (
    FIRST_MARK_MS,
    MAX_PER_SWEEP,
    MS_PER_DAY,
    Step,
    bot_ids,
    decide,
    favorite_guild,
    guild_key,
    parse_days,
    parse_erase,
    plan_batch,
    radio_guild,
)
from empiremuse.rules.playlist_cover import state_guild, state_id

pytestmark = pytest.mark.critical

NOW = FIRST_MARK_MS + 200 * MS_PER_DAY
TERM = 90 * MS_PER_DAY


def step(present, mark):
    return decide(present, mark, bots=["1", "2"], now_ms=NOW, days=90)


def mark(left_at, bots=("1", "2")):
    return {"left_at": left_at, "bots": list(bots)}


@pytest.mark.parametrize(
    ("present", "stored", "expected"),
    [
        (None, None, Step.KEEP),
        (None, mark(NOW - TERM), Step.KEEP),
        (True, None, Step.KEEP),
        (True, mark(NOW - TERM), Step.CLEAR),
        (False, None, Step.MARK),
        (False, mark(NOW - TERM + 1), Step.WAIT),
        (False, mark(NOW - TERM), Step.DUE),
        (False, mark(NOW - TERM, bots=["2", "3"]), Step.DUE),
        (False, mark(NOW - TERM, bots=["3", "12"]), Step.MARK),
        (False, mark(NOW - TERM, bots=[]), Step.MARK),
        (False, {"left_at": NOW - TERM}, Step.MARK),
        (False, {"left_at": NOW - TERM, "bots": "12"}, Step.MARK),
    ],
)
def test_only_a_proven_absence_of_this_pool_past_the_term_is_due(present, stored, expected):
    assert step(present, stored) is expected


@pytest.mark.parametrize(
    "left_at", [NOW + 1, "1800000000000", None, True, 0, -1, FIRST_MARK_MS - 1, float(NOW - TERM), [NOW - TERM]]
)
def test_a_mark_with_an_absurd_date_starts_again(left_at):
    assert step(False, mark(left_at)) is Step.MARK
    assert step(False, {"bots": ["1"]}) is Step.MARK


@pytest.mark.parametrize(
    ("due", "stored", "erased"),
    [(20, 20, 20), (21, 41, 0), (21, 42, 20), (21, 21, 0), (1, 1, 1), (0, 0, 0)],
)
def test_a_mass_deletion_is_capped_or_refused(due, stored, erased):
    assert plan_batch(range(due), stored) == (range(erased) if erased or not due else ())
    assert MAX_PER_SWEEP == 20


@pytest.mark.parametrize("key", ["", "0", "012", " 12", "12 ", "12:", ":12", "1a", "-1", "١٢", "1" * 21, 12, None])
def test_a_malformed_key_belongs_to_no_server(key):
    assert guild_key(key) is None
    for value in (key, f"{key}:12:3", "x:12", "12:x", "012:12", "12:012", "0:12", "12:0"):
        assert radio_guild(value) is None and favorite_guild(value) is None
    assert state_guild(f"{key}:jukebox:{'a' * 32}") is None or key == 12


def test_the_whole_key_gives_the_server():
    assert (guild_key("12"), radio_guild("1:12"), favorite_guild("12:1")) == (12, 12, 12)
    assert state_guild(state_id(12, "jukebox", "Rock")) == 12
    assert state_guild("12") is None and state_guild("12:jukebox:curto") is None


def test_the_mark_keeps_the_bots_in_order():
    assert bot_ids([12, 2]) == ["2", "12"]


@pytest.mark.parametrize(
    ("raw", "days"),
    [
        ("90", 90),
        (45, 45),
        ("1", 30),
        (0, 30),
        ("-5", 30),
        (9999, 365),
        ("abc", None),
        ("9.5", None),
        (True, None),
        ([], None),
    ],
)
def test_the_term_stays_between_30_and_365_days(raw, days):
    assert parse_days(raw) == days


@pytest.mark.parametrize(
    ("raw", "erase"),
    [
        (True, True),
        ("TRUE ", True),
        (False, False),
        ("false", False),
        ("1", None),
        ("yes", None),
        (1, None),
        ([True], None),
    ],
)
def test_only_true_turns_the_deletion_on(raw, erase):
    assert parse_erase(raw) is erase
