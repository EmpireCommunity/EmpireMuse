"""Links do Spotify: o host é conferido por igualdade, e o link que o bot mostra ou abre é montado do tipo e do id. Regra pura."""

import pytest

from empiremuse.rules.spotify_links import SpotifyLink, http_short_link, parse_link, short_link, valid_user_id
from empiremuse.rules.urls import URL_REG

ID = "37i9dQZF1DXcBWIGoYBM5M"


@pytest.mark.critical
@pytest.mark.parametrize(
    ("raw", "kind", "ident"),
    [
        (f"https://open.spotify.com/playlist/{ID}?si=abc", "playlist", ID),
        (f"https://open.spotify.com/intl-pt/track/{ID}", "track", ID),
        (f"HTTPS://Open.Spotify.com/album/{ID}/", "album", ID),
        (f"https://open.spotify.com/embed/playlist/{ID}", "playlist", ID),
        (f"https://open.spotify.com/intl-es-419/album/{ID}", "album", ID),
        (f"https://open.spotify.com/embed/intl-pt/track/{ID}", "track", ID),
        (f"https://open.spotify.com/artist/{ID}/discography/all", "artist", ID),
        (f"https://open.spotify.com/user/ana/playlist/{ID}", "playlist", ID),
        (f" https://open.spotify.com/track/{ID} um texto depois", "track", ID),
        ("https://open.spotify.com/user/ana", "user", "ana"),
        ("https://open.spotify.com/user/ana.maria-silva_1?si=x", "user", "ana.maria-silva_1"),
        ("https://open.spotify.com/user/jo%C3%A3o%20s", "user", "joão s"),
        ("https://open.spotify.com/user/a%2Fb", "user", "a/b"),
    ],
)
def test_recognised_links(raw, kind, ident):
    assert parse_link(raw) == SpotifyLink(kind, ident)


@pytest.mark.critical
@pytest.mark.parametrize(
    ("link", "url"),
    [
        (SpotifyLink("playlist", ID), f"https://open.spotify.com/playlist/{ID}"),
        (SpotifyLink("user", "a.b-c"), "https://open.spotify.com/user/a.b-c"),
        (SpotifyLink("user", "joão/../x?y#z"), "https://open.spotify.com/user/jo%C3%A3o%2F..%2Fx%3Fy%23z"),
        (SpotifyLink("user", "ana.!"), "https://open.spotify.com/user/ana.%21"),
        (SpotifyLink("user", "ana."), "https://open.spotify.com/user/ana%2E"),
    ],
)
def test_the_link_is_built_from_the_kind_and_the_id(link, url):
    assert link.url == url and parse_link(url) == link


@pytest.mark.regression
@pytest.mark.parametrize("text", ["<{}>", "({})", "{}, e mais", "{}.", "{};", "{}!", "*{}*", "**(<{}>)**..."])
def test_the_punctuation_around_a_link_in_a_message_is_not_part_of_it(text):
    """O pedido digitado passa pelo ``URL_REG``, que leva junto a pontuação colada no fim."""
    found = [
        URL_REG.findall(text.format(link))[0]
        for link in (f"https://open.spotify.com/track/{ID}", "https://spotify.link/abc")
    ]
    assert parse_link(found[0]) == SpotifyLink("track", ID) and short_link(found[1]) == "https://spotify.link/abc"


OTHER_HOSTS = [
    "https://open.spotify.com.example.org/playlist/{id}",
    "https://open.spotify.comx/playlist/{id}",
    "https://open.spotify.com./playlist/{id}",
    "https://openxspotify.com/playlist/{id}",
    "https://xopen.spotify.com/playlist/{id}",
    "https://open.spotify.com:443/playlist/{id}",
    "https://open.spotify.com:8443/playlist/{id}",
    "https://ana@open.spotify.com/playlist/{id}",
    "https://open.spotify.com@example.org/playlist/{id}",
    "https://open.spotify.com\\@example.org/playlist/{id}",
    "https://example.org/https://open.spotify.com/playlist/{id}",
    "http://open.spotify.com/playlist/{id}",
    "https://open.spotify.com\t.example.org/playlist/{id}",
    "ytsearch:https://open.spotify.com/playlist/{id}",
]


@pytest.mark.regression
@pytest.mark.parametrize("raw", OTHER_HOSTS)
def test_links_are_checked_by_exact_host(raw):
    assert parse_link(raw.format(id=ID)) is None


@pytest.mark.critical
@pytest.mark.parametrize(
    "raw",
    [
        None,
        5,
        "",
        "nome de uma música",
        "https://open.spotify.com/",
        "https://open.spotify.com/playlist",
        f"https://open.spotify.com/playlist/{ID}%2F..",
        f"https://open.spotify.com/episode/{ID}",
        "https://open.spotify.com/user/..",
        "https://open.spotify.com/user/%2E",
        "https://open.spotify.com/user/a%0Ab",
        "https://open.spotify.com/user/%FF",
        "https://open.spotify.com/user/" + "a" * 65,
        "https://[open.spotify.com/user/ana",
    ],
)
def test_what_is_not_a_supported_link(raw):
    assert parse_link(raw) is None


@pytest.mark.regression
@pytest.mark.parametrize(
    "raw",
    [
        "http://spotify.link/abc",
        "https://spotify.linkx/abc",
        "https://spotify.linkx.example.org/abc",
        "https://spotify.link.example.org/abc",
        "https://spotify.link./abc",
        "https://spotify.link:8443/abc",
        "https://ana@spotify.link/abc",
        "https://spotify.linK/abc",
        "https://spotify.link",
        "https://spotify.link/",
        f"https://open.spotify.com/playlist/{ID}",
    ],
)
def test_short_links_are_checked_by_exact_host(raw):
    assert short_link(raw) is None


@pytest.mark.critical
@pytest.mark.parametrize(
    ("raw", "found"),
    [
        ("http://spotify.link/abc", True),
        ("HTTP://Spotify.link/abc>", True),
        ("https://spotify.link/abc", False),
        ("http://spotify.link.example.org/abc", False),
        ("http://spotify.link/", False),
        ("nome de uma música", False),
        (None, False),
    ],
)
def test_a_short_link_without_https_is_recognised_to_explain_it(raw, found):
    assert http_short_link(raw) is found


@pytest.mark.critical
def test_a_short_link_keeps_its_path_and_query():
    assert short_link("https://Spotify.link/AbC1?x=1 texto") == "https://spotify.link/AbC1?x=1"


@pytest.mark.critical
@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("ana.b-c", True),
        ("a" * 64, True),
        ("a" * 65, False),
        ("", False),
        (".", False),
        ("..", False),
        ("a\nb", False),
        (None, False),
    ],
)
def test_user_ids(value, ok):
    assert valid_user_id(value) is ok
