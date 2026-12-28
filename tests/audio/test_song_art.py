"""A capa de uma música do Spotify nunca é a da playlist: ela é procurada pelo id da música (T-1240)."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from empiremuse.player.saved import item_of, saved_cover, track_of
from empiremuse.player.snapshot import cover_link
from empiremuse.rules.cover import DEFAULT_COVER_HOSTS, parse_cover_hosts
from empiremuse.rules.spotify_links import is_song_art, song_link
from empiremuse.rules.user_playlists import Item
from empiremuse.utils.music.audio_sources.spotify import SpotifyClient
from empiremuse.utils.music.cover_fetch import CoverError
from empiremuse.utils.music.models import LavalinkTrack
from empiremuse.utils.music.player_covers import PlayerCovers
from empiremuse.utils.music.song_art import SongArt
from tests.audio.test_md_link_fontes import info_lavalink
from tests.audio.test_player_covers import JPEG, webp

pytestmark = pytest.mark.asyncio

PAGE = "https://open.spotify.com/track/"
LIST_ART = "https://i.scdn.co/image/ab67706f00000002" + "a" * 24
ALBUM_ART = "https://image-cdn-fa.spotifycdn.com/image/ab67616d00001e02" + "b" * 24
OTHER_ALBUM = "https://i.scdn.co/image/ab67616d0000b273" + "c" * 24


async def playlist(cover=LIST_ART):
    """A playlist como o bot a lê quando só a página pública responde."""
    songs = [
        {"uri": f"spotify:track:id{n}", "title": f"Música {n}", "subtitle": "Artista", "duration": 1} for n in "12"
    ]
    entity = {"name": "Lista", "coverArt": {"sources": [{"url": cover}]}, "trackList": songs}
    data = json.dumps({"props": {"pageProps": {"state": {"data": {"entity": entity}}}}})
    response = MagicMock(
        status=200, text=AsyncMock(return_value=f'<script id="__NEXT_DATA__" type="application/json">{data}</script>')
    )
    session = MagicMock()
    session.__aenter__.return_value.get = MagicMock(return_value=MagicMock(__aenter__=AsyncMock(return_value=response)))
    client = SpotifyClient("id", "secret")
    client.request = AsyncMock(return_value={"name": "Lista", "images": [{"url": cover}]})
    bot = MagicMock()
    bot.pool.playlist_cache = {}
    with patch("empiremuse.utils.music.audio_sources.spotify.ClientSession", return_value=session):
        return await client.get_tracks(bot, 1, "https://open.spotify.com/playlist/abc")


class Site:
    """O oEmbed: responde ``image`` para qualquer música, ou falha com ``error``."""

    def __init__(self, image=ALBUM_ART, error=None):
        self.image, self.error, self.asked = image, error, []

    async def __call__(self, url):
        self.asked.append(url.query["url"])
        await asyncio.sleep(0)
        if self.error is not None:
            raise self.error
        return json.dumps({"thumbnail_url": self.image}).encode()


@pytest.mark.regression
async def test_a_playlist_song_asks_for_its_own_art_and_the_message_keeps_the_playlist_image():
    found = await playlist()
    assert found.thumb == LIST_ART
    assert [track.info["artworkUrl"] for track in found.tracks] == ["", ""]
    assert [cover_link(track) for track in found.tracks] == [PAGE + "id1", PAGE + "id2"]
    assert [track.thumb for track in found.tracks] == [LIST_ART] * 2  # a mensagem do Discord, como antes
    assert item_of(found.tracks[0]).cover_url is None  # nem vai para o banco


@pytest.mark.regression
async def test_what_was_stored_with_the_playlist_image_asks_for_the_right_one():
    def live(image):
        return LavalinkTrack("id", info_lavalink(sourceName="spotify", uri=PAGE + "id1", artworkUrl=image), requester=1)

    def saved(url, image):
        return Item("item", "spotify", "Música", "Artista", 1, url, image)

    assert cover_link(live(LIST_ART)) == saved_cover(saved(PAGE + "id1", LIST_ART)) == PAGE + "id1"
    assert cover_link(live(ALBUM_ART)) == saved_cover(saved(PAGE + "id1", ALBUM_ART)) == ALBUM_ART
    assert track_of(saved(PAGE + "id1", LIST_ART), 1).thumb == LIST_ART  # a mensagem não perde o que mostrava
    assert saved_cover(saved("https://soundcloud.com/a/b", LIST_ART)) == LIST_ART  # a regra é só do Spotify


@pytest.mark.regression
async def test_the_image_of_a_short_playlist_is_the_first_album_and_not_the_song():
    song = (await playlist(OTHER_ALBUM)).tracks[1]
    song.info["artworkUrl"] = OTHER_ALBUM  # como numa fila de antes da correção
    assert cover_link(song) == PAGE + "id2"


@pytest.mark.parametrize(
    ("image", "own"),
    [
        (ALBUM_ART, True),
        (OTHER_ALBUM, True),
        (LIST_ART, False),
        ("https://mosaic.scdn.co/640/" + ("ab67616d00001e02" + "b" * 24) * 4, False),
        ("https://i.scdn.co/image/" + ("ab67616d00001e02" + "b" * 24) * 4, False),
        (ALBUM_ART.replace("spotifycdn.com", "spotifycdn.com.example.org"), False),
        (ALBUM_ART + "?x=1", False),
        (None, False),
    ],
)
async def test_only_a_whole_album_id_on_a_spotify_host_is_song_art(image, own):
    assert is_song_art(image) is own


async def test_one_question_per_song_for_the_screen_and_the_message():
    site, covers_asked = Site(), []

    async def fetch(url):
        covers_asked.append(str(url))
        return JPEG

    art = SongArt(fetch=site)
    covers = PlayerCovers(
        parse_cover_hosts(DEFAULT_COVER_HOSTS),
        fetch=fetch,
        convert=AsyncMock(return_value=(webp(10), webp(20))),
        quiet=AsyncMock(),
        ready=lambda: True,
        art=art.find,
    )
    song = (await playlist()).tracks[0]

    link = cover_link(song)
    small, large, _ = await asyncio.gather(covers.webp(link, 96, 1), covers.webp(link, 480, 2), art.fill(song))

    assert (small.webp, large.webp) == (webp(10), webp(20))
    assert (site.asked, covers_asked) == ([PAGE + "id1"], [ALBUM_ART])
    assert song.thumb == cover_link(song) == ALBUM_ART


@pytest.mark.parametrize(
    "site", [Site(LIST_ART), Site("https://127.0.0.1/x.jpg"), Site(error=OSError()), Site(image=None)]
)
async def test_without_an_answer_there_is_no_cover_and_it_is_not_asked_again(site):
    art, song = SongArt(fetch=site, clock=lambda: 0.0), song_link(PAGE + "id1")
    covers = PlayerCovers(parse_cover_hosts("*"), fetch=AsyncMock(), ready=lambda: True, art=art.find)

    assert (await covers.webp(song.url, 96, 1)).webp is None
    track = (await playlist()).tracks[0]
    await art.fill(track)
    assert len(site.asked) == 1 and track.thumb == LIST_ART


async def test_the_found_address_still_passes_the_host_list():
    fetch = AsyncMock()
    covers = PlayerCovers(
        parse_cover_hosts("i.ytimg.com"), fetch=fetch, ready=lambda: True, art=SongArt(fetch=Site()).find
    )
    assert (await covers.webp(PAGE + "id1", 96, 1)).webp is None
    fetch.assert_not_awaited()


async def test_a_429_stops_the_questions_for_as_long_as_spotify_asks():
    now = [0.0]
    site = Site(error=CoverError("status", status=429, retry_after="30"))
    art = SongArt(fetch=site, clock=lambda: now[0])
    songs = [song_link(PAGE + f"id{n}") for n in range(3)]

    assert await art.find(songs[0]) is await art.find(songs[1]) is None
    assert len(site.asked) == 1
    site.error, now[0] = None, 31.0
    assert await art.find(songs[1]) == ALBUM_ART


@pytest.mark.regression
async def test_a_shorter_429_does_not_cut_a_longer_pause():
    waits, asked = iter(["120", "1"]), []

    async def fetch(url):
        asked.append(url)
        raise CoverError("status", status=429, retry_after=next(waits))

    now = [0.0]
    art = SongArt(fetch=fetch, clock=lambda: now[0])
    await asyncio.gather(*(art.find(song_link(PAGE + f"id{n}")) for n in range(2)))
    now[0] = 60.0
    assert await art.find(song_link(PAGE + "id3")) is None
    assert len(asked) == 2
