"""As playlists do servidor no player: quem vê qual servidor, o link que nunca sai e as mesmas portas de ``POST /player/resolve``. A
loja (``ServerStore``), a busca, as sessões e as faixas são as de verdade; só o banco, o Discord e o nó de áudio são de mentira."""

import logging
from unittest.mock import patch

import pytest

from empiremuse.player.results import Refused
from empiremuse.player.snapshot import cover_link
from empiremuse.rules.playlists import SCOPE_RADIO, Playlist
from empiremuse.utils.music.models import LavalinkPlaylist, LavalinkTrack
from empiremuse.utils.servers import ServerStore
from tests.api.support import ApiTestCase, body_of, error_code
from tests.api.test_openapi_contract import SpecChecker, documented, load_spec
from tests.audio.test_md_link_fontes import info_lavalink
from tests.persistence.test_servers_store import SERVERS, Banco
from tests.support.audio_node import AudioNode
from tests.support.formatos_reais import faixa_youtube
from tests.support.live_world import LiveWorld, join_pools

pytestmark = pytest.mark.critical

LIST, OPEN = "/api/v1/player/server-playlists", "/api/v1/player/server-playlists/{id}/open"
ME, OTHER, OUTSIDE = 1001, 2002, 3003
SECRET = "PLsegredo00001"
ROCK, FAR = f"https://www.youtube.com/playlist?list={SECRET}", "https://www.youtube.com/playlist?list=PLsegredo00002"
MIXED = f"https://www.youtube.com/watch?v=dQw4w9WgXcQ&list={SECRET}3"
SPOTIFY_SONG = "https://open.spotify.com/track/id"
LIST_ART, OWN_ART = (f"https://i.scdn.co/image/ab67616d0000b273{letter * 24}" for letter in "ab")
SPEC = load_spec()
CHECKER = SpecChecker(SPEC)


def real_list(url=ROCK):
    """O que o nó devolve, nas classes que o bot usa: cada faixa guarda no próprio link a lista por onde foi aberta."""
    data = {"loadType": "PLAYLIST_LOADED", "playlistInfo": {"name": "Rock do nó", "selectedTrack": -1}, "tracks": []}
    found = LavalinkPlaylist(data, url=url)
    for n in range(2):
        info = faixa_youtube(n).info
        info["uri"] = f"https://www.youtube.com/watch?v=dQw4w9WgXc{n}"
        found.tracks.append(LavalinkTrack(id_=f"id{n}", info=info, requester=ME, playlist=found))
    assert SECRET in found.tracks[0].uri
    return found


def soundcloud_and_spotify():
    """Uma lista do SoundCloud e uma do Spotify em que a imagem da playlist foi parar na primeira música."""
    links = ("https://soundcloud.com/a/sets/" + SECRET, f"https://open.spotify.com/playlist/{SECRET}")
    sound, spotify = (
        LavalinkPlaylist(
            {"playlistInfo": {"name": "Lista"}, "tracks": []},
            url=url,
            pluginInfo={"type": "playlist", "artworkUrl": LIST_ART},
        )
        for url in links
    )
    for found, uri, image in (
        (sound, "https://soundcloud.com/a/b", LIST_ART),
        (spotify, f"{SPOTIFY_SONG}1", LIST_ART),
        (spotify, f"{SPOTIFY_SONG}2", OWN_ART),
    ):
        source = "soundcloud" if found is sound else "spotify"
        info = info_lavalink(sourceName=source, uri=uri, artworkUrl=image)
        found.tracks.append(LavalinkTrack("id", info, requester=ME, playlist=found))
    return dict(zip(links, (sound, spotify), strict=True))


class ServerPlaylistsCase(ApiTestCase):
    def make_pool(self):
        self.here, self.there = LiveWorld((ME,), guild_id=1, queue=[]), LiveWorld((OTHER,), guild_id=2, queue=[])
        pool = join_pools(self.here, self.there)
        self.here.bot.identifier = "TOKEN"  # o principal
        self.node = AudioNode("ytsearch", sources=("youtube",), answers={ROCK: real_list()})
        for world in (self.here, self.there):
            world.bot.music.nodes = {"n": self.node}
        pool.bots, pool.spotify, pool.deezer = [], None, None
        self.banco = pool.database = Banco()
        pool.servers = ServerStore(pool)
        return pool

    def setUp(self):
        super().setUp()
        self.add(1, "Rock", ROCK, icon="🎸")
        self.add(1, "Site", f"https://exemplo.com/{SECRET}")
        self.add(1, "Rádio", f"{ROCK}9", scope=SCOPE_RADIO)
        self.add(2, "Longe", FAR)
        self.mine = self.new_session()

    def add(self, gid, name, url, *, icon=None, scope="jukebox"):
        playlist = Playlist(0, name, "uma descrição", (), url, icon)
        self.io_loop.run_sync(lambda: self.pool.servers.playlists.add(gid, playlist, scope=scope))

    def stored(self, gid=1):
        return self.banco.docs[(*SERVERS, str(gid))]["playlists"]

    def ask(self, session=None):
        response = self.api("GET", "/player/server-playlists", session=session or self.mine)
        CHECKER.check("GET", LIST, response)
        return response

    def items(self, session=None):
        return body_of(self.ask(session))["items"]

    def open(self, wanted, session=None):
        response = self.api("POST", f"/player/server-playlists/{wanted}/open", session=session or self.mine)
        CHECKER.check("POST", OPEN, response)
        return response

    def queue(self, ref, session=None):
        body, headers = {"items": [{"ref": ref}]}, {"Idempotency-Key": "chave-de-teste-1"}
        return self.api("POST", "/player/queue", session=session or self.mine, body=body, headers=headers)


class ListTest(ServerPlaylistsCase):
    def test_the_jukebox_ones_in_the_order_of_the_server_without_any_link(self):
        response = self.ask()

        items = body_of(response)["items"]
        assert [(i["name"], i["source"], i["icon"]) for i in items] == [("Rock", "youtube", "🎸"), ("Site", None, None)]
        assert SECRET not in response.body.decode() and "http" not in response.body.decode()

    def test_an_unreadable_item_and_an_icon_that_is_not_an_emoji_never_leave(self):
        self.stored()[0]["icon"] = "<:segredo:123456789012345678>"
        self.stored()[1]["url"] = f"ftp://{SECRET}"
        self.pool.servers = ServerStore(self.pool)

        assert [(i["name"], i["icon"]) for i in self.items()] == [("Rock", None)]

    def test_the_id_only_changes_with_the_link_and_is_not_the_same_in_another_server(self):
        self.add(2, "Rock", ROCK)
        before = self.items()[0]["id"]
        self.stored()[0]["name"] = "Outro nome"
        self.pool.servers = ServerStore(self.pool)
        renamed = self.items()[0]["id"]
        self.stored()[0]["url"] = f"{ROCK}7"
        self.pool.servers = ServerStore(self.pool)

        assert before == renamed != self.items()[0]["id"]
        assert before not in {i["id"] for i in self.items(self.new_session(str(OTHER)))}

    def test_the_panel_sees_the_server_of_the_call_and_nothing_outside_one(self):
        far = self.items(self.new_session(str(OTHER)))

        assert [i["name"] for i in far] == ["Longe"]
        assert self.items(self.new_session(str(OUTSIDE))) == []

    def test_who_leaves_the_call_during_the_read_sees_nothing(self):
        self.pool.servers, find = ServerStore(self.pool), self.banco.find_doc

        async def leaves(*args, **kw):
            self.here.leave(ME)
            return await find(*args, **kw)

        with patch.object(self.banco, "find_doc", leaves):
            assert self.items() == []

    def test_a_gateway_that_is_down_does_not_say_that_the_person_is_in_the_call(self):
        self.here.without_player()
        self.here.gateway = False

        assert self.items() == []

    def test_a_call_without_a_player_counts(self):
        self.here.without_player()

        assert [i["name"] for i in self.items()] == ["Rock", "Site"]

    def test_the_activity_sees_only_its_own_server(self):
        in_far = self.new_activity_session(str(ME), guild_id=2)  # a pessoa está na call do servidor 1

        assert [i["name"] for i in self.items(in_far)] == ["Longe"]


class OpenTest(ServerPlaylistsCase):
    def test_opens_like_a_link_and_the_song_goes_to_the_queue_without_the_playlist_link(self):
        response = self.open(self.items()[0]["id"])
        body = body_of(response)
        queued = self.queue(body["items"][0]["ref"])
        self.here.player.current = self.here.player.queue[0]
        playing = self.api("GET", "/player", session=self.mine)

        assert (body["kind"], body["name"], body["total"], len(body["items"])) == ("list", "Rock do nó", 2, 2)
        assert (
            body["items"][0]["url"] == body_of(playing)["track"]["url"] == "https://www.youtube.com/watch?v=dQw4w9WgXc0"
        )
        assert self.node.asked == [ROCK] and body_of(queued)["added"] == 1
        assert SECRET not in response.body.decode() + playing.body.decode()

    def test_a_video_stored_inside_a_playlist_opens_the_playlist_and_never_asks_with_the_links(self):
        self.stored()[0]["url"] = MIXED
        self.pool.servers = ServerStore(self.pool)
        self.node.answers[f"{ROCK}3"] = real_list()

        response = self.open(self.items()[0]["id"])

        assert (response.code, body_of(response)["kind"]) == (200, "list")
        assert self.node.asked == [f"{ROCK}3"]

    @pytest.mark.regression
    def test_a_single_song_stored_as_a_playlist_does_not_show_its_link(self):
        video = "dQw4w9WgXcQ"
        self.stored()[0]["url"] = url = f"https://www.youtube.com/watch?v={video}"
        self.pool.servers = ServerStore(self.pool)
        song = LavalinkTrack("id", {**faixa_youtube(0).info, "uri": url, "identifier": video}, requester=ME)
        self.node.answers[url] = [song]

        response = self.open(self.items()[0]["id"])

        body = body_of(response)
        assert (body["kind"], body["item"]["url"]) == ("track", None) and video not in response.body.decode()
        assert body_of(self.queue(body["item"]["ref"]))["added"] == 1
        assert self.here.player.queue[0].uri == url

    @pytest.mark.regression
    def test_a_song_taken_to_another_server_carries_nothing_of_the_playlist_and_keeps_its_cover(self):
        self.node.info["sourceManagers"] += ["soundcloud", "spotify"]
        self.node.answers.update(answers := soundcloud_and_spotify())
        for name, url in zip(("Som", "Verde"), answers, strict=True):
            self.add(1, name, url)
        ids = {item["name"]: item["id"] for item in self.items()}
        songs = [item for name in ("Rock", "Som", "Verde") for item in body_of(self.open(ids[name]))["items"]]
        self.here.leave(ME)
        self.there.join(ME)

        order = {"items": [{"ref": song["ref"]} for song in songs]}
        queued = self.api(
            "POST", "/player/queue", session=self.mine, body=order, headers={"Idempotency-Key": "chave-de-teste-2"}
        )

        assert body_of(queued)["added"] == len(songs) == 5
        tracks = list(self.there.player.queue)
        assert [(track.playlist_name, track.playlist_url) for track in tracks] == [("", "")] * 5
        assert SECRET not in "".join(str(track.info) for track in tracks)
        assert [track.uri for track in tracks[1:]] == [
            "https://www.youtube.com/watch?v=dQw4w9WgXc1",
            "https://soundcloud.com/a/b",
            f"{SPOTIFY_SONG}1",
            f"{SPOTIFY_SONG}2",
        ]
        assert [cover_link(track) for track in tracks[2:]] == [LIST_ART, f"{SPOTIFY_SONG}1", OWN_ART]
        assert SECRET in self.node.answers[ROCK].tracks[0].uri  # a resposta do nó, que fica no cache, não muda

    def test_an_unknown_id_and_one_of_another_server_are_the_same_404(self):
        far = self.items(self.new_session(str(OTHER)))[0]["id"]
        answers = [self.open(far), self.open("0" * 32), self.open(far, self.new_activity_session(str(ME), guild_id=1))]

        errors = [{**body_of(answer)["error"], "request_id": ""} for answer in answers]
        assert [answer.code for answer in answers] == [404] * 3 and errors[0] == errors[1] == errors[2]
        assert self.node.asked == []

    def test_the_activity_session_opens_nothing_with_the_person_in_another_server(self):
        in_far = self.new_activity_session(str(ME), guild_id=2)

        response = self.open(self.items(in_far)[0]["id"], in_far)

        assert (response.code, error_code(response)) == (409, "not_in_voice")
        assert self.node.asked == []

    def test_who_left_the_call_opens_nothing_and_who_leaves_during_the_wait_gets_nothing(self):
        wanted, ask = self.items()[0]["id"], self.node.get_tracks

        async def leaves(query, **kw):
            self.here.leave(ME)
            return await ask(query, **kw)

        self.node.get_tracks = leaves
        during = self.open(wanted)
        after = self.open(wanted)

        assert (during.code, after.code) == (404, 404)
        assert len(self.node.asked) == 1

    def test_the_activity_gets_nothing_if_the_person_leaves_the_call_during_the_wait(self):
        session, ask = self.new_activity_session(str(ME), guild_id=1), self.node.get_tracks
        wanted = self.items(session)[0]["id"]

        async def leaves(query, **kw):
            self.here.leave(ME)
            return await ask(query, **kw)

        self.node.get_tracks = leaves

        response = self.open(wanted, session)
        assert (response.code, error_code(response)) == (409, "not_in_voice")

    def test_a_session_that_ends_during_a_wait_gets_nothing(self):
        wanted, ask, find = self.items()[0]["id"], self.node.get_tracks, self.banco.find_doc

        async def ends(query, **kw):
            self.store.destroy_user(str(ME))
            return await ask(query, **kw)

        async def ends_reading(*args, **kw):
            self.store.destroy_user(str(ME))
            return await find(*args, **kw)

        self.node.get_tracks = ends
        opened = self.open(wanted)
        self.banco.find_doc = ends_reading
        self.pool.servers = ServerStore(self.pool)
        listed = self.ask(self.new_session())

        assert (opened.code, listed.code) == (401, 401)

    def test_a_stored_link_that_is_no_longer_accepted_is_refused_without_the_link(self):
        response = self.open(self.items()[1]["id"])

        assert (response.code, error_code(response)) == (422, "url_refused")
        assert SECRET not in response.body.decode() and self.node.asked == []

    def test_the_link_is_in_no_error_and_in_no_log(self):
        wanted, heard = self.items()[0]["id"], []
        handler = logging.Handler()
        handler.emit = lambda record: heard.append(handler.format(record))
        handler.setFormatter(logging.Formatter("%(message)s"))
        root, level = logging.getLogger(), logging.getLogger().level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            self.node.answers[ROCK] = RuntimeError(f"falhou em {ROCK}")
            failed = self.open(wanted)
            self.banco.read_error = True
            with patch.object(self.banco, "find_doc", side_effect=OSError(f"falhou em {ROCK}")):
                self.pool.servers = ServerStore(self.pool)
                down = self.open(wanted)
        finally:
            root.removeHandler(handler)
            root.setLevel(level)

        assert (error_code(failed), error_code(down)) == ("node_unavailable", "bot_unavailable")
        assert heard and SECRET not in "\n".join(heard) + failed.body.decode() + down.body.decode()

    def test_opening_and_resolving_spend_the_same_limit(self):
        for _ in range(15):
            assert self.open("0" * 32).code == 404

        assert self.api("POST", "/player/resolve", session=self.mine, body={"url": ROCK}).code == 429


class ContractTest(ServerPlaylistsCase):
    def test_every_documented_status_is_seen(self):
        got, wanted = set(), self.items()[0]["id"]

        def call(method, path, status, *, session=None):
            response = self.api(method, path.removeprefix("/api/v1").replace("{id}", wanted), session=session)
            assert response.code == status, (path, response.body)
            got.add(CHECKER.check(method, path, response))

        for method, path in (("GET", LIST), ("POST", OPEN)):
            call(method, path, 200, session=self.new_session())
            call(method, path, 401)
            with patch.object(self.pool.servers.playlists, "list", side_effect=RuntimeError("falha")):
                call(method, path, 500, session=self.new_session())
            with patch.object(self.banco, "find_doc", side_effect=OSError("falha")):
                self.pool.servers = ServerStore(self.pool)
                call(method, path, 503, session=self.new_session())
        for code, status in (("forbidden", 403), ("not_in_voice", 409), ("url_refused", 422), ("cooldown", 429)):
            with patch.object(self.ctx.player_search, "open_saved", return_value=Refused(code)):
                call("POST", OPEN, status, session=self.new_session())
        wanted = "0" * 32
        call("POST", OPEN, 404, session=self.new_session())
        last = self.new_session()
        for _ in range(30):
            self.api("GET", "/player/server-playlists", session=last)
        call("GET", LIST, 429, session=last)

        assert {item for item in documented(SPEC) if item[1] in (LIST, OPEN)} == got
