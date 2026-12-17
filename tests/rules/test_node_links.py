"""Links de playlist: a chave do cache e o link enviado ao nó saem dos mesmos ids; o que não é lido por inteiro não tem chave."""

import pytest

from empiremuse.rules.node_links import read_node_link, shown_url

pytestmark = pytest.mark.critical

SP = "37i9dQZF1DXcBWIGoYBM5M"
V = "dQw4w9WgXcQ"
YT, MUSIC = "https://www.youtube.com", "https://music.youtube.com"


@pytest.mark.parametrize(
    ("raw", "key", "sent"),
    [
        (f"{YT}/playlist?list=PL1&si=x", "youtube:PL1", f"{YT}/playlist?list=PL1"),
        ("http://m.youtube.com/playlist/?list=PL1", "youtube:PL1", f"{YT}/playlist?list=PL1"),
        (f"({YT}/playlist?list=PL1), e mais", "youtube:PL1", f"{YT}/playlist?list=PL1"),
        (f"{YT}/watch?v={V}&list=PL_1-a&index=3", "youtube:PL_1-a", f"{YT}/watch?v={V}&list=PL_1-a"),
        (f"https://youtu.be/{V}?list=PL1&si=x", "youtube:PL1", f"{YT}/watch?v={V}&list=PL1"),
        (f"{YT}/shorts/{V}?list=PL1&si=x", "youtube:PL1", f"{YT}/watch?v={V}&list=PL1"),
        (f"https://m.youtube.com/live/{V}?list=PL1", "youtube:PL1", f"{YT}/watch?v={V}&list=PL1"),
        (f"{YT}/embed/{V}?list=PL1", "youtube:PL1", f"{YT}/watch?v={V}&list=PL1"),
        (f"{YT}/embed/videoseries?list=PL1", "youtube:PL1", f"{YT}/playlist?list=PL1"),
        (f"{MUSIC}/playlist?list=OLAK5uy_1&si=x", "youtube:OLAK5uy_1", f"{MUSIC}/playlist?list=OLAK5uy_1"),
        (f"{MUSIC}/watch?v={V}&list=PL1", "youtube:PL1", f"{MUSIC}/watch?v={V}&list=PL1"),
        (f"{YT}/watch?v={V}&list=RD{V}&start_radio=1", None, f"{YT}/watch?v={V}&list=RD{V}"),
        ("https://www.deezer.com/br/playlist/12?utm=x", "deezer:playlist:12", "https://www.deezer.com/playlist/12"),
        ("http://deezer.com/album/12/", "deezer:album:12", "https://www.deezer.com/album/12"),
        ("https://www.deezer.com/artist/12", "deezer:artist:12", "https://www.deezer.com/artist/12"),
        ("https://soundcloud.com/ana/sets/a_b-1?si=x", "soundcloud:ana:a_b-1", "https://soundcloud.com/ana/sets/a_b-1"),
        ("https://m.soundcloud.com/ana/sets/uma", "soundcloud:ana:uma", "https://soundcloud.com/ana/sets/uma"),
        (
            f"https://open.spotify.com/intl-pt/album/{SP}?si=x",
            f"spotify:album:{SP}",
            f"https://open.spotify.com/album/{SP}",
        ),
        (f"https://open.spotify.com/track/{SP}?si=x", None, f"https://open.spotify.com/track/{SP}"),
    ],
)
def test_a_link_read_whole_has_the_key_and_the_sent_link_from_the_same_ids(raw, key, sent):
    raw = raw.lstrip("(")  # o ``URL_REG`` já começa em ``http``
    link = read_node_link(raw)
    assert (link.cache_key, link.url) == (key, sent)
    assert read_node_link(sent) == link


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "nome de uma música",
        f"ytsearch:{YT}/playlist?list=PL1",
        f"{YT}/watch?v={V}",
        f"{YT}/watch?list=PL1",
        f"{YT}/outra?list=PL1",
        f"{YT}/playlist?list=PL1&list=PL2",
        f"{YT}/playlist?list=PL1;a=b",
        f"{YT}/playlist?list=PL1%2F2",
        f"{YT}/watch?v=curto&list=PL1",
        f"{YT}/shorts/{V}",
        f"{YT}/shorts/curto?list=PL1",
        f"{YT}/shorts/{V}/outro?list=PL1",
        f"{YT}/watch?v={V}&v={V}&list=PL1",
        "https://www.youtube.com:8443/playlist?list=PL1",
        "https://example.org/playlist?list=PL1",
        "https://youtu.be/playlist?list=PL1",
        "https://www.deezer.com/br/profile/12",
        "https://www.deezer.com/track/12",
        "https://www.deezer.com/album/12a",
        "https://www.deezer.com/album/12/outro",
        "https://soundcloud.com/ana/uma",
        "https://soundcloud.com/ana/sets/uma/s-AbC",
        "https://soundcloud.com/ana/sets/a:b",
        "https://soundcloud.com/ana/sets/uma?si=x&secret_token=s-AbC",
        "https://soundcloud.com/ana/sets/uma?secret%5Ftoken=s-AbC",
    ],
)
def test_what_is_not_read_whole(raw):
    assert read_node_link(raw) is None


@pytest.mark.parametrize(
    ("raw", "source", "shown"),
    [
        ("https://music.apple.com/br/album/x/12", "applemusic", True),
        ("https://geo.music.apple.com/br/album/x/12", "applemusic", True),
        ("https://listen.tidal.com/album/12", "tidal", True),
        ("https://deezer.page.link/abc", "deezer", True),
        ("https://spotify.link/abc", "spotify", True),
        ("https://soundcloud.com/ana/sets/uma/s-AbC", "soundcloud", True),
        ("https://ana.bandcamp.com/album/uma", "bandcamp", True),
        ("https://example.org/lista", "fonte nova", True),
        ("https://example.org/lista", "applemusic", False),
        ("https://example.org/lista", "deezer", False),
        ("https://example.org/lista", "spotify", False),
        ("https://www.deezer.com/br/profile/12", "applemusic", False),
    ],
)
def test_a_received_link_is_shown_only_with_tracks_of_its_site(raw, source, shown):
    assert shown_url(raw, {source}) == (raw if shown else "")
