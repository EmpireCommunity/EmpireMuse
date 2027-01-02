"""Uma música bloqueada é reconhecida só por ids exatos, venha a faixa do nó, de um site ou de uma playlist salva."""

import pytest

from empiremuse.rules.track_block import KEY_MAX, Blocked, blocked_from_doc, keys_of, link_key, track_key

pytestmark = pytest.mark.critical

VIDEO = "dQw4w9WgXcQ"


@pytest.mark.parametrize(
    ("info", "keys"),
    [
        ({"sourceName": "youtube", "identifier": VIDEO, "isrc": None}, {f"youtube:{VIDEO}"}),
        (
            {"sourceName": "spotify", "identifier": "4uLU6hMCjMI75M1A2tKUQC", "isrc": "gb-arl-93-00135"},
            {"spotify:4uLU6hMCjMI75M1A2tKUQC", "isrc:GBARL9300135"},
        ),
        # a música salva numa playlist só traz o link
        (
            {"sourceName": "deezer", "identifier": "", "uri": "https://www.deezer.com/br/track/781592622"},
            {"deezer:781592622"},
        ),
        # no SoundCloud o identificador é o endereço do áudio, que muda: vale o link público
        (
            {
                "sourceName": "soundcloud",
                "identifier": "U:https://api-v2.soundcloud.com/media/soundcloud:tracks:1/x/stream/hls",
                "uri": "https://soundcloud.com/Artista/Faixa-1?in=outro/sets/lista",
            },
            {"soundcloud:artista/faixa-1"},
        ),
        (
            {"sourceName": "http", "identifier": "https://x.example/a.mp3?token=s", "uri": "https://x.example/a.mp3"},
            set(),
        ),
        ({"sourceName": "last.fm", "identifier": "", "uri": "https://www.last.fm/music/A/_/B"}, set()),
        ({"sourceName": "youtube", "identifier": None, "isrc": "curto"}, set()),
    ],
)
def test_a_track_is_known_by_its_exact_ids_only(info, keys):
    assert keys_of({"title": "Igual", "author": "Igual", **info}) == keys


@pytest.mark.parametrize(
    ("url", "key"),
    [
        (f"https://youtu.be/{VIDEO}?si=x", f"youtube:{VIDEO}"),
        (f"https://music.youtube.com/watch?v={VIDEO}&list=PLabc", f"youtube:{VIDEO}"),
        ("https://open.spotify.com/intl-pt/track/4uLU6hMCjMI75M1A2tKUQC", "spotify:4uLU6hMCjMI75M1A2tKUQC"),
        ("https://music.apple.com/br/album/nome/1440833081?i=1440833098", "applemusic:1440833098"),
        ("https://tidal.com/browse/track/77646169", "tidal:77646169"),
        ("https://m.soundcloud.com/Artista/Faixa?utm=x", "soundcloud:artista/faixa"),
        ("https://soundcloud.com/artista/faixa/s-segredo", None),
        ("https://artista.bandcamp.com/track/faixa", None),  # o link não traz o id
        ("https://open.spotify.com/album/4uLU6hMCjMI75M1A2tKUQC", None),
        ("https://exemplo.com/track/1", None),
        (None, None),
    ],
)
def test_the_link_of_a_single_track_says_its_id(url, key):
    assert link_key(url) == key


@pytest.mark.parametrize("identifier", ["", None, 5, "a b", "a\nb", "x" * KEY_MAX])
def test_what_is_not_an_id_is_never_a_key(identifier):
    assert track_key("youtube", identifier) is None


def test_an_unreadable_detail_never_unblocks_the_track():
    assert blocked_from_doc({"_id": "youtube:x", "reason": 1, "at": "ontem", "isrc": []}) == Blocked(
        "youtube:x", "", "other", 0
    )
    assert [blocked_from_doc(doc) for doc in ({}, {"_id": 5}, {"_id": "youtube:"})] == [None] * 3
