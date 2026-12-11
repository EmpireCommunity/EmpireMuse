"""Regras puras do ``CardSpec`` do disco da Jukebox C: texto de fora limpo e no teto, call privada e animação."""

import pytest

from empiremuse.rules.card import (
    STATION_MAX,
    TITLE_MAX,
    CardSpec,
    CardState,
    make_radio,
    make_track,
    motion_allowed,
    seal,
)

pytestmark = pytest.mark.critical

HOSTILE = [
    "abc‮def",
    "@everyone ouçam",
    "<@&123> cargo",
    "discord.gg/x convite",
    "veja https://evil.example/a",
    "[clique](https://evil.example)",
    "linha\nnova\ttab",
    "privado",
    "z" + "́" * 300,
    "x" * 100_000,
    "🎵 emoji",
    "ß" * 8,  # ``upper`` dobra: o teto vale depois dele
]


def utf16(text: str) -> int:
    return sum(2 if ord(c) > 0xFFFF else 1 for c in text)


def spec(**changes) -> CardSpec:
    base = CardSpec(
        state=CardState.PLAYING,
        hidden=False,
        track=make_track(title="Evidências"),
        cover="https://i.ytimg.com/vi/x/hqdefault.jpg?sig=1",
        radio=None,
        motion=True,
    )
    return base._replace(**changes)


def assert_clean(text: str, limit: int) -> None:
    assert utf16(text) <= limit
    for bad in ("‮", "\n", "\t", "", "@everyone", "<@&", "://", "discord.gg", "](", "́" * 5):
        assert bad not in text


@pytest.mark.parametrize("hostile", HOSTILE)
def test_external_text_reaches_the_card_clean_and_capped(hostile):
    track = make_track(title=hostile)
    radio = make_radio(name=hostile)

    assert_clean(track.title, TITLE_MAX)
    assert_clean(radio.name, STATION_MAX)
    assert "\\" not in track.title, "a imagem não leva escape de markdown"


@pytest.mark.parametrize("state", list(CardState))
def test_private_call_hides_track_cover_and_radio(state):
    radio = make_radio(name="Rádio X", logo_key="u-1")
    sealed = seal(spec(hidden=True, state=state, radio=radio))

    assert sealed.track is None and sealed.cover is None and sealed.radio is None
    assert sealed.state is state and sealed.hidden


def test_a_public_call_keeps_the_facts():
    assert seal(spec()) == spec()


@pytest.mark.parametrize(
    ("disc_motion", "state", "expected"),
    [
        (None, CardState.PLAYING, True),
        (True, CardState.STREAM, True),
        (False, CardState.PLAYING, False),
        (True, CardState.PAUSED, False),
        (True, CardState.RADIO_LIVE, False),
        (None, CardState.IDLE, False),
    ],
)
def test_motion_needs_the_setting_and_a_playing_state(disc_motion, state, expected):
    assert motion_allowed(disc_motion, state) is expected
