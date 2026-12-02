"""Regras puras do ícone da playlist pela capa (Alto): o classificador só monta o metadado de host exato e id estrito (IC1), os hosts de
arte são fixos (IC3), o nome é só ``plc_`` + 20 hex, a busca respeita a janela de 1 h, o despejo protege o recém-criado e o coletor só
apaga ``plc_*`` órfão de verdade (IC6)."""

import pytest

from empiremuse.rules.playlist_cover import (
    ALL_PLATFORMS,
    DEEZER,
    GC_GRACE_S,
    GC_MAX_DELETES,
    REFRESH_MIN_S,
    SOUNDCLOUD,
    SPOTIFY,
    YOUTUBE,
    CoverState,
    IndexEntry,
    Listed,
    art_host_allowed,
    choose_emoji,
    classify,
    cover_key_for,
    is_plc_name,
    needs_fetch,
    parse_block_target,
    pick_evictions,
    plan_collection,
    plc_name,
    snowflake_ms,
    state_from_doc,
    state_id,
    still_deletable,
)

pytestmark = pytest.mark.critical

YT_LIST = "PLx0sYbCqOb8TBPRdmBHs5Iftvv9TPboYG"
SP_ID = "37i9dQZF1DXcBWIGoYBM5M"
COVER_HEX = "0123456789abcdef0123"
NOW = 1_800_000_000.0


def emoji_id_at(seconds: float) -> int:
    """Um id de emoji (snowflake) criado no instante ``seconds`` (Unix)."""
    return (int(seconds * 1000) - 1420070400000) << 22


@pytest.mark.parametrize(
    ("url", "platform", "query_url"),
    [
        (
            f"https://www.youtube.com/playlist?list={YT_LIST}",
            YOUTUBE,
            f"https://www.youtube.com/playlist?list={YT_LIST}",
        ),
        (
            f"https://music.youtube.com/watch?v=abc&list={YT_LIST}",
            YOUTUBE,
            f"https://www.youtube.com/playlist?list={YT_LIST}",
        ),
        ("https://www.deezer.com/pt/playlist/908622995", DEEZER, None),
        ("https://soundcloud.com/forss/sets/soulhack", SOUNDCLOUD, "https://soundcloud.com/forss/sets/soulhack"),
        (
            f"https://open.spotify.com/intl-pt/playlist/{SP_ID}?si=x",
            SPOTIFY,
            f"https://open.spotify.com/playlist/{SP_ID}",
        ),
    ],
)
def test_the_metadata_url_is_rebuilt_from_the_id_never_from_the_stored_url(url, platform, query_url):
    source = classify(url, ALL_PLATFORMS)

    assert source is not None and source.platform == platform
    assert dict(source.meta_query).get("url") == query_url
    if platform == DEEZER:
        assert (source.meta_host, source.meta_path) == ("api.deezer.com", "/playlist/908622995")


@pytest.mark.parametrize(
    "url",
    [
        f"https://www.youtube.com.evil.com/playlist?list={YT_LIST}",  # host parecido
        f"https://evilyoutube.com/playlist?list={YT_LIST}",
        f"https://www.youtube.com./playlist?list={YT_LIST}",  # ponto final
        f"https://WWW.YOUTUBE.COM/playlist?list={YT_LIST}",  # maiúsculas no texto gravado
        "https://youtu.be/abc?list=PLabc",  # link curto
        "https://spotify.link/abc",
        "https://link.deezer.com/s/abc",
        "https://on.soundcloud.com/abc",
        f"https://www.youtube.com:443/playlist?list={YT_LIST}",  # porta, mesmo a 443
        f"https://user:pw@www.youtube.com/playlist?list={YT_LIST}",  # credencial
        f"https://www.youtube.com@evil.com/playlist?list={YT_LIST}",
        f"http://www.youtube.com/playlist?list={YT_LIST}",
        "https://www.youtube.com/playlist?list=PL/../x",  # id com / e ..
        "https://www.youtube.com/playlist?list=PLa%26url%3Dhttps://evil",  # & codificado vira parte do id
        "https://www.youtube.com/playlist?list=PLabc&list=PLdef",  # dois list
        f"https://www.youtube.com/playlist?list={YT_LIST}#frag",  # fragmento
        "https://www.youtube.com/playlist?list=PLab#c",
        "https://www.deezer.com/playlist/../user/1",
        "https://www.deezer.com/playlist/12%2F..%2F34",
        "https://www.deezer.com/playlist/123/",
        "https://soundcloud.com/a/sets/b/../../x",
        "https://soundcloud.com/A/sets/b",
        "https://www.youtube.com/playlist?list=PLab c",
        "https://www.youtube.com\\@evil.com/playlist?list=PLabc",
        "https://www.youtube.com/playlist?list=PLábc",
        f"https://open.spotify.com/playlist/{SP_ID}x",
        "",
        None,
        42,
        "https://www.youtube.com/playlist?list=" + "a" * 3000,
    ],
)
def test_hostile_or_unknown_urls_get_no_cover_and_no_request(url):
    assert classify(url, ALL_PLATFORMS) is None


def test_spotify_stays_off_by_default_terms_forbid_crop_and_overlay():
    assert classify(f"https://open.spotify.com/playlist/{SP_ID}") is None
    assert classify(f"https://www.youtube.com/playlist?list={YT_LIST}") is not None


@pytest.mark.parametrize(
    ("platform", "host", "allowed"),
    [
        (YOUTUBE, "i.ytimg.com", True),
        (YOUTUBE, "i.ytimg.com.evil.com", False),
        (YOUTUBE, "img.youtube.com", False),
        (SPOTIFY, "i.scdn.co", True),
        (SPOTIFY, "mosaic.scdn.co", False),
        (DEEZER, "cdn-images.dzcdn.net", True),
        (DEEZER, "dzcdn.net", False),
        (DEEZER, "a.b.dzcdn.net", False),
        (SOUNDCLOUD, "i1.sndcdn.com", True),
        (SOUNDCLOUD, "i1.sndcdn.com.", False),
        (SOUNDCLOUD, "i.ytimg.com", False),  # host de outra plataforma
        ("bandcamp", "f4.bcbits.com", False),
    ],
)
def test_art_hosts_are_fixed_per_platform(platform, host, allowed):
    assert art_host_allowed(platform, host) is allowed


def test_the_name_is_plc_plus_20_hex_from_the_pixels_and_nothing_else_matches():
    key = cover_key_for(b"\x00" * 16)

    assert is_plc_name(plc_name(key)) and len(key) == 20
    for name in ("plc_" + "A" * 20, "plc_" + "0" * 19, "plc_" + "0" * 21, "plcx" + "0" * 20, "play", "plc_x"):
        assert not is_plc_name(name)
    assert parse_block_target(f"  PLC_{COVER_HEX.upper()} ") == COVER_HEX and parse_block_target("plc_zz") is None


def state(*, url="u", key=COVER_HEX, checked=NOW, fetched=NOW) -> CoverState:
    return CoverState(1, "jukebox", "n", url, key, checked, fetched)


@pytest.mark.parametrize(
    ("current", "url", "now", "expected"),
    [
        (None, "u", NOW, True),
        (state(), "u", NOW + 60, False),
        (state(), "outra", NOW + 60, False),  # troca dentro da hora: mantém a chave anterior (C9)
        (state(), "outra", NOW + REFRESH_MIN_S, True),
        (state(), "u", NOW + 7 * 86400, True),
        (state(fetched=NOW + 7 * 86400 - 10), "u", NOW + 7 * 86400, False),
        (state(key=None), "u", NOW + 60, False),
        (state(key=None), "u", NOW + REFRESH_MIN_S, True),  # falha: nova tentativa depois da hora
    ],
)
def test_a_playlist_is_fetched_at_most_once_an_hour(current, url, now, expected):
    assert needs_fetch(current, url, now) is expected


def test_a_bad_stored_state_is_dropped_and_a_bad_key_becomes_none():
    good = {
        "guild_id": 1,
        "scope": "jukebox",
        "name_hash": "n",
        "url_hash": "u",
        "cover_key": "../x",
        "checked_at": 1,
        "fetched_at": 1,
    }

    assert state_from_doc(good).cover_key is None
    assert state_from_doc({**good, "guild_id": True}) is None
    assert state_from_doc("x") is None
    assert state_id(5, "jukebox", "Rock") == state_id(5, "jukebox", "ROCK")


def test_cover_wins_over_icon_only_while_d1_says_so():
    assert choose_emoji("<:plc:1>", "🎸", "▶️", cover_over_icon=True) == "<:plc:1>"
    assert choose_emoji("<:plc:1>", "🎸", "▶️", cover_over_icon=False) == "🎸"
    assert choose_emoji(None, None, "▶️", cover_over_icon=True) == "▶️"


def test_eviction_takes_orphans_first_then_lru_and_never_a_fresh_one():
    hour_ms = 3_600_000
    now_ms = int(NOW * 1000)
    index = {
        plc_name("a" * 20): IndexEntry(1, now_ms - 2 * hour_ms, now_ms - 10),  # em uso, recente
        plc_name("b" * 20): IndexEntry(2, now_ms - 2 * hour_ms, now_ms - 5 * hour_ms),  # em uso, antigo
        plc_name("c" * 20): IndexEntry(3, now_ms - 2 * hour_ms, now_ms),  # órfão
        plc_name("d" * 20): IndexEntry(4, now_ms - 60_000, 0),  # órfão recém-criado: protegido
    }

    assert pick_evictions(index, {"a" * 20, "b" * 20}, 2, now_ms) == [plc_name("c" * 20), plc_name("b" * 20)]
    assert pick_evictions(index, {"a" * 20, "b" * 20}, 0, now_ms) == []


def old(name: str) -> Listed:
    return Listed(name, emoji_id_at(NOW - 7200))


def test_the_collector_touches_only_exact_plc_names_after_a_full_scan():
    orphan = old(plc_name("e" * 20))
    listing = [old("play"), old("plc_X"), old("plc_" + "E" * 20), orphan, old(plc_name(COVER_HEX))]
    since = {"e" * 20: NOW - GC_GRACE_S, COVER_HEX: NOW - GC_GRACE_S}

    assert plan_collection(listing, frozenset({COVER_HEX}), since, NOW, purge=False) == [orphan]
    assert plan_collection(listing, None, since, NOW, purge=False) == []  # sem varredura completa, nada
    assert plan_collection(listing, frozenset(), {"e" * 20: NOW - 60}, NOW, purge=False) == []  # carência de 10 min


def test_the_collector_spares_fresh_emojis_and_stops_at_50_even_when_purging():
    fresh = Listed(plc_name("f" * 20), emoji_id_at(NOW - 60))
    many = [old(plc_name(f"{i:020x}")) for i in range(GC_MAX_DELETES + 10)]
    since = {f"{i:020x}": 0.0 for i in range(GC_MAX_DELETES + 10)} | {"f" * 20: 0.0}

    assert fresh not in plan_collection([fresh, *many], frozenset(), since, NOW, purge=False)
    assert len(plan_collection([fresh, *many], frozenset(), since, NOW, purge=False)) == GC_MAX_DELETES
    purged = plan_collection([old("play"), fresh, *many], None, {}, NOW, purge=True)
    assert len(purged) == GC_MAX_DELETES and old("play") not in purged and fresh in purged


def test_the_recheck_refuses_a_key_that_gained_a_reference_or_left_the_listing():
    item = old(plc_name(COVER_HEX))

    assert still_deletable(item, frozenset(), frozenset({item.emoji_id}), NOW)
    assert not still_deletable(item, frozenset({COVER_HEX}), frozenset({item.emoji_id}), NOW)
    assert not still_deletable(item, frozenset(), frozenset(), NOW)
    assert snowflake_ms(emoji_id_at(NOW)) == int(NOW * 1000)
