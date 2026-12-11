"""Os fatos do disco (``utils/music/card_facts.py``): o ``CardSpec`` montado do player (call privada, estados, R, texto de
fora, animação, capa) e as regras puras da barra de texto de 15 s. Player de mentira, sem rede nem relógio."""

from collections import deque
from types import SimpleNamespace

import pytest

from empiremuse.rules.card import CardState
from empiremuse.utils.music.card_facts import CardSettings, build, text_bar_interval_s, text_bar_segment

pytestmark = pytest.mark.critical

SETTINGS = CardSettings()
COVER = "https://i.scdn.co/image/abc"
SECRET = "Segredo da Call"


class Track(SimpleNamespace):
    def __init__(self, title="Noite em Órbita", *, stream=False, autoplay=False, source="spotify", requester=7, **kw):
        fields = dict(
            single_title=title,
            authors_string="Lua Violeta",
            album_name="Órbita Lenta",
            playlist_name="",
            info={"sourceName": source},
            is_stream=stream,
            duration=209_000,
            requester=requester,
            autoplay=autoplay,
            track_loops=0,
            thumb=COVER,
        )
        fields.update(kw)
        super().__init__(**fields)


def channel(private=False):
    perms = SimpleNamespace(view_channel=not private, connect=True)
    return SimpleNamespace(
        name=SECRET, guild=SimpleNamespace(default_role="everyone"), permissions_for=lambda _r: perms
    )


def player(*, current=None, voice="public", view=None, station=None, **kw):
    voice_channel = {"public": channel(), "private": channel(private=True), "none": None}[voice]
    members = {7: SimpleNamespace(display_name="Alex"), 8: SimpleNamespace(display_name="Bia")}
    guild = SimpleNamespace(
        me=SimpleNamespace(display_name="Muse 2", voice=SimpleNamespace(channel=voice_channel)),
        get_member=members.get,
    )
    jukebox = SimpleNamespace(view=lambda _p: view, station_view=lambda _p: station)
    bot = SimpleNamespace(pool=SimpleNamespace(radio=SimpleNamespace(jukebox=jukebox, locations=None)))
    base = dict(guild=guild, bot=bot, current=current, paused=False, position=72_400, queue=deque(), played=deque())
    base.update(volume=80, queue_autoplay=deque(), autoplay=False, nightcore=False, keep_connected=False)
    base.update(restrict_mode=False, loop=False)
    base.update(kw)
    return SimpleNamespace(**base)


def radio_view(on_air=True, title="Faixa ICY @everyone"):
    return SimpleNamespace(
        uuid="u-1",
        name="Boa FM",
        title=title,
        country="BR",
        place_node=None,
        codec="mp3",
        bitrate=128,
        attempt=0 if on_air else 2,
        on_air=on_air,
        vote=None,
    )


# ---------------------------------------------------------------------- call privada


@pytest.mark.parametrize("voice", ["private", "none"])
def test_a_private_or_unknown_call_shows_nothing_of_what_plays(voice):
    queue = deque([Track("Próxima", requester=8)])
    spec = build(player(current=Track(), voice=voice, queue=queue), SETTINGS)

    assert spec.hidden and spec.track is None and spec.cover is None and spec.radio is None
    assert SECRET not in repr(spec) and "Alex" not in repr(spec) and "Próxima" not in repr(spec)


@pytest.mark.regression
def test_a_private_call_card_shows_the_track_only_in_the_call_own_chat():
    in_chat = player(current=Track(), voice="private")
    in_chat.guild.me.voice.channel.id = 700
    elsewhere = player(current=Track(), voice="private", text_channel=SimpleNamespace(id=701))
    elsewhere.guild.me.voice.channel.id = 700
    in_chat.text_channel = SimpleNamespace(id=700)

    assert build(in_chat, SETTINGS).hidden is False and build(elsewhere, SETTINGS).hidden is True


def test_a_private_call_in_radio_mode_hides_the_icy_title():
    spec = build(player(voice="private", view=radio_view()), SETTINGS)

    assert spec.hidden and spec.radio is None and spec.state is CardState.RADIO_LIVE


# ---------------------------------------------------------------------- estados


@pytest.mark.parametrize(
    ("kw", "state"),
    [
        ({}, CardState.IDLE),
        ({"current": Track()}, CardState.PLAYING),
        ({"current": Track(), "paused": True}, CardState.PAUSED),
        ({"current": Track(stream=True)}, CardState.STREAM),
        ({"current": Track(stream=True), "paused": True}, CardState.PAUSED),
    ],
)
def test_the_state_title_and_cover(kw, state):
    spec = build(player(**kw), SETTINGS)

    assert spec.state is state
    assert (spec.track.title if spec.track else None) == ("Noite em Órbita" if "current" in kw else None)
    assert spec.cover == (COVER if "current" in kw else None)


@pytest.mark.parametrize(("on_air", "state"), [(True, CardState.RADIO_LIVE), (False, CardState.RADIO_RETRY)])
def test_radio_mode_reads_the_view_without_track_or_cover(on_air, state):
    spec = build(player(current=Track(), view=radio_view(on_air)), SETTINGS)

    assert spec.state is state and spec.track is None and spec.cover is None
    assert spec.radio == ("Boa FM", "u-1") and spec.motion is False


def test_hostile_track_text_reaches_the_card_clean():
    spec = build(player(current=Track("Hit\n@everyone discord.gg/x")), SETTINGS)

    assert "\n" not in spec.track.title and "@everyone" not in spec.track.title and "discord.gg" not in spec.track.title
    assert "\\" not in spec.track.title  # a imagem não leva escape de markdown


@pytest.mark.parametrize(
    ("saved", "paused", "motion"), [(None, False, True), (False, False, False), (True, True, False)]
)
def test_the_disc_moves_only_if_the_server_allows_and_it_is_playing(saved, paused, motion):
    spec = build(player(current=Track(), paused=paused), SETTINGS._replace(disc_motion=saved))

    assert spec.motion is motion


def test_no_cover_url_outside_https_reaches_the_spec():
    assert build(player(current=Track(thumb="http://10.0.0.1/x.png")), SETTINGS).cover is None


# ---------------------------------------------------------------------- barra em texto de 15 s (opção C)


@pytest.mark.parametrize(
    ("position_ms", "duration_ms", "segment"),
    [
        (0, 209_000, 0),
        (17_000, 209_000, 0),
        (18_000, 209_000, 1),  # cada segmento vale cerca de 17,4 s numa faixa de 3:29
        (209_000, 209_000, 12),
        (400_000, 209_000, 12),  # passou do fim: barra cheia
        (10_000, 0, None),  # duração desconhecida
        (None, 209_000, None),
        (-1, 209_000, None),
    ],
)
def test_the_text_bar_has_12_segments(position_ms, duration_ms, segment):
    assert text_bar_segment(position_ms, duration_ms) == segment


def test_a_track_edits_the_text_bar_at_most_12_times():
    segments = {text_bar_segment(ms, 209_000) for ms in range(0, 209_001, 15_000)}

    assert len(segments) <= 12


@pytest.mark.parametrize(("playing", "interval"), [(0, 15), (75, 15), (76, 16), (375, 75), (True, 15), ("x", 15)])
def test_the_text_bar_interval_grows_with_the_players_on_the_bot(playing, interval):
    assert text_bar_interval_s(playing) == interval
