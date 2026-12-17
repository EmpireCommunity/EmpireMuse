"""Playlists pedidas por link: o que vai ao nó, o que fica no cache e o link que aparece. Nó de verdade com a sessão HTTP falsa."""

import contextlib
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from cachetools import TTLCache

from empiremuse.i18n.service import get_i18n
from empiremuse.music_cog.tracks import TracksMixin
from empiremuse.utils.music.errors import GenericError
from empiremuse.utils.music.models import LavalinkPlaylist, LavalinkTrack
from empiremuse.wavelink.node import PLAYLIST_CACHE_PREFIX, Node

pytestmark = pytest.mark.asyncio

SP = "37i9dQZF1DXcBWIGoYBM5M"
SPOTIFY = f"https://open.spotify.com/playlist/{SP}"
YT = "https://www.youtube.com"
FIRST, SECOND = "a" * 11, "b" * 11


class AudioNode:
    """Guarda o que foi pedido e devolve uma playlist de ``source`` com as faixas ``ids``."""

    def __init__(self, source="spotify", ids=(FIRST, SECOND), name="L", sources=()):
        self.asked, self.cache, self.source, self.ids, self.name = [], {}, source, ids, name
        self.node = node = Node.__new__(Node)
        node.version, node.identifier, node.password = 4, "no", "x"
        node.rest_uri, node.session = "http://127.0.0.1:1", self
        node._client = NS(bot=NS(pool=NS(playlist_cache=self.cache)))
        node.info, node.search_providers, node.players = {"sourceManagers": list(sources)}, ["ytsearch"], {}
        node.available, node.get_tracks = True, node._get_tracks

    def _track(self, ident):
        info = {"identifier": ident, "title": "M", "author": "B", "length": 1, "isStream": False}
        return {"encoded": "E", "info": info | {"sourceName": self.source, "uri": f"https://example.org/{ident}"}}

    def answer(self):
        return {"info": {"name": self.name}, "pluginInfo": {}, "tracks": [self._track(i) for i in self.ids]}

    @contextlib.asynccontextmanager
    async def get(self, url, **_):
        self.asked.append(parse_qs(urlsplit(url).query)["identifier"][0])
        yield NS(status=200, json=AsyncMock(return_value={"loadType": "playlist", "data": self.answer()}))

    @property
    def keys(self):
        return [key.removeprefix(PLAYLIST_CACHE_PREFIX) for key in self.cache]

    async def load(self, query, requester=1):
        return await self.node._get_tracks(
            query, track_cls=LavalinkTrack, playlist_cls=LavalinkPlaylist, requester=requester
        )


@pytest.mark.regression
@pytest.mark.parametrize(
    ("query", "source", "key", "url"),
    [
        (f"{SPOTIFY}?si=x", "spotify", f"spotify:playlist:{SP}", SPOTIFY),
        (f"{YT}/playlist?list=PL1&si=x", "youtube", "youtube:PL1", f"{YT}/playlist?list=PL1"),
        ("https://www.deezer.com/br/album/12?utm=x", "deezer", "deezer:album:12", "https://www.deezer.com/album/12"),
        (
            "https://soundcloud.com/ana/sets/uma?si=x",
            "soundcloud",
            "soundcloud:ana:uma",
            "https://soundcloud.com/ana/sets/uma",
        ),
    ],
    ids=["spotify", "youtube", "deezer", "soundcloud"],
)
async def test_the_cache_key_the_sent_link_and_the_shown_link_are_the_same(query, source, key, url):
    node = AudioNode(source)
    result = await node.load(query)
    assert node.asked == [url] and result.url == url and node.keys == [key]
    await node.load(url)
    assert len(node.asked) == 1


@pytest.mark.regression
@pytest.mark.parametrize(
    ("query", "source", "url"),
    [
        (f"{YT}/outra?list=PL1", "youtube", f"{YT}/outra?list=PL1"),
        ("https://soundcloud.com/ana/sets/uma/s-AbC", "soundcloud", "https://soundcloud.com/ana/sets/uma/s-AbC"),
        ("https://music.apple.com/br/album/x/12", "applemusic", "https://music.apple.com/br/album/x/12"),
        ("https://example.org/a", "spotify", ""),
        ("https://example.org/a", "deezer", ""),
        ("https://example.org/a", "applemusic", ""),
    ],
)
async def test_a_link_not_read_whole_goes_as_it_came_and_is_not_stored(query, source, url):
    node = AudioNode(source)
    result = await node.load(query)
    assert node.asked == [query] and node.cache == {} and result.url == url
    assert not any("list=" in track.uri for track in result.tracks)


@pytest.mark.regression
async def test_tracks_of_another_source_are_not_stored():
    node = AudioNode("deezer")
    await node.load(f"{YT}/playlist?list=PL1")
    assert node.cache == {}


@pytest.mark.critical
async def test_a_video_of_a_playlist_starts_by_it():
    node = AudioNode("youtube")
    result = await node.load(f"https://youtu.be/{SECOND}?list=PL1")
    assert [track.ytid for track in result.tracks] == [SECOND, FIRST]
    assert node.asked == [f"{YT}/watch?v={SECOND}&list=PL1"] and node.keys == ["youtube:PL1"]
    assert result.url == f"{YT}/playlist?list=PL1"


@pytest.mark.critical
async def test_a_youtube_music_album_keeps_its_name_and_link():
    node, link = AudioNode("youtube", name="Album - Uma"), "https://music.youtube.com/playlist?list=OLAK5uy_1"
    for _ in range(2):  # a resposta do nó e, depois, a do cache
        result = await node.load(f"{link}&si=x")
        assert result.name == "Uma" and len(node.asked) == 1
        assert result.tracks[0].info["pluginInfo"] == {"type": "album", "albumName": "Uma", "albumUrl": link}


# ---------------------------------------------------------------------- o cache de playlists

PLAYLIST_1 = f"{YT}/playlist?list=PL1"


@pytest.mark.regression
async def test_each_request_of_a_playlist_has_its_own_tracks():
    node = AudioNode("youtube")
    first = await node.load(PLAYLIST_1, requester=1)
    first.tracks[0].info["extra"]["track_loops"] = 3
    second, third = [await node.load(PLAYLIST_1, requester=n) for n in (2, 3)]
    assert len(node.asked) == 1
    assert [[t.requester for t in p.tracks] for p in (first, second, third)] == [[1, 1], [2, 2], [3, 3]]
    assert [p.tracks[0].track_loops for p in (first, second, third)] == [3, 0, 0]


@pytest.mark.regression
async def test_the_order_of_a_playlist_does_not_depend_on_the_request_before():
    node = AudioNode("youtube")
    orders = [
        [track.ytid for track in (await node.load(link)).tracks]
        for link in (f"{YT}/watch?v={SECOND}&list=PL1", PLAYLIST_1, f"{YT}/shorts/{SECOND}?list=PL1", PLAYLIST_1)
    ]
    assert orders == [[SECOND, FIRST], [FIRST, SECOND]] * 2 and len(node.asked) == 1


@pytest.mark.regression
async def test_a_read_does_not_renew_the_time():
    now, node = [0], AudioNode("youtube")
    node.cache = node.node._client.bot.pool.playlist_cache = TTLCache(maxsize=5, ttl=100, timer=lambda: now[0])
    for now[0], asked in ((0, 1), (60, 1), (99, 1), (101, 2)):
        await node.load(PLAYLIST_1)
        assert len(node.asked) == asked


@pytest.mark.regression
async def test_what_is_stored_is_the_answer_of_the_node():
    node = AudioNode("youtube")
    before = json.dumps(node.answer())
    for requester in (1, 2):
        await node.load(f"{YT}/watch?v={SECOND}&list=PL1", requester=requester)
    (stored,) = node.cache.values()
    data = json.loads(stored)["data"]
    data["info"] = data.pop("playlistInfo")
    assert data == json.loads(before) and "requester" not in stored


@pytest.mark.regression
async def test_an_entry_of_the_format_before_is_not_used():
    node = AudioNode("youtube")
    node.cache["youtube:PL1"] = {"loadType": "playlist", "data": {"tracks": []}}
    assert len((await node.load(PLAYLIST_1)).tracks) == 2 and node.asked == [PLAYLIST_1]


# ---------------------------------------------------------------------- a busca do cog


def cog_with(monkeypatch, audio, spotify):
    monkeypatch.setattr(Node, "is_available", True)
    monkeypatch.setattr("empiremuse.music_cog.tracks.ensure_link_is_public", AsyncMock())
    deezer = NS(get_tracks=AsyncMock(return_value=None))
    pool = NS(config={"FORCE_USE_DEEZER_CLIENT": False}, spotify=spotify, deezer=deezer, i18n=get_i18n())
    cog = TracksMixin()
    cog.bot = NS(music=NS(nodes={"no": audio.node}), pool=pool, spotify=spotify)
    return cog


@pytest.mark.critical
@pytest.mark.parametrize("sources", [["spotify"], []], ids=["nó com Spotify", "nó sem Spotify"])
async def test_a_pasted_link_loads_by_the_node_or_by_the_bot(monkeypatch, sources):
    audio, spotify = AudioNode(sources=sources), NS(get_tracks=AsyncMock(return_value=["faixa"]))
    cog = cog_with(monkeypatch, audio, spotify)
    tracks, _ = await cog.get_tracks(f"{SPOTIFY}?si=x>", NS(guild=None), NS(id=1), source=False)
    if sources:
        assert tracks.url == SPOTIFY and audio.asked == [SPOTIFY] and not spotify.get_tracks.await_count
    else:
        assert tracks == ["faixa"] and audio.asked == [] and spotify.get_tracks.await_count == 1


@pytest.mark.regression
@pytest.mark.parametrize("client", [True, False], ids=["com o cliente do Spotify", "sem credenciais"])
async def test_a_playlist_by_a_short_link_always_has_a_link(monkeypatch, client):
    short, audio = "https://spotify.link/abc", AudioNode(sources=["spotify"])
    spotify = NS(open_short_link=AsyncMock(return_value=NS(url=SPOTIFY))) if client else None
    cog = cog_with(monkeypatch, audio, spotify)
    tracks, _ = await cog.get_tracks(short, NS(guild=None), NS(id=1), source=False)
    assert audio.asked == [tracks.url] == [SPOTIFY if client else short]


@pytest.mark.regression
@pytest.mark.parametrize("sources", [["spotify"], []], ids=["nó com Spotify", "nó sem Spotify"])
async def test_a_short_link_the_bot_cannot_open_goes_only_to_a_node_with_spotify(monkeypatch, sources):
    short, audio = "https://spotify.link/abc", AudioNode(sources=sources)
    spotify = NS(open_short_link=AsyncMock(side_effect=GenericError("não abriu")))
    request = cog_with(monkeypatch, audio, spotify).get_tracks(short, NS(guild=None), NS(id=1), source=False)
    if sources:
        tracks, _ = await request
        assert audio.asked == [short] and tracks.url == short
    else:
        with pytest.raises(GenericError, match="não abriu"):
            await request
        assert audio.asked == []


@pytest.mark.critical
async def test_a_short_link_without_https_gets_an_explanation(monkeypatch):
    cog = cog_with(monkeypatch, AudioNode(), None)
    with pytest.raises(GenericError, match="precisa começar com"):
        await cog.get_tracks("http://spotify.link/abc", NS(guild=NS(id=1, preferred_locale=None)), NS(id=1))
