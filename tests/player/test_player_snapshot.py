"""``player/snapshot``: o que a tela recebe. ``me.can`` é comparado com a resposta de verdade do serviço, papel a papel."""

import json
from collections import deque
from types import SimpleNamespace as NS

import pytest

from empiremuse.player import snapshot
from empiremuse.player.call import look, others_in_queue, resolve_call
from empiremuse.player.results import Actor, Done, Refused, Voted
from empiremuse.rules.skip_vote import Action, Ballot, SongVotes
from empiremuse.utils.music.live_mark import mark_live
from empiremuse.utils.music.models import LavalinkTrack, PartialTrack
from tests.support.live_world import LiveWorld, tune

pytestmark = pytest.mark.asyncio

ME = 1
ROLES = ("staff", "mover", "dj_role", "named", "requester", "creator", "self_promoted", "nobody", "deafened")
SCENES = ("song", "own_queue", "nothing_before", "radio", "radio_opening", "no_song", "idle", "closed")


def world_as(who, scene="song", restricted=False):
    """A pessoa 1 é ``who`` numa call de três; ``scene`` é o que o player está fazendo."""
    queue = {"nothing_before": [], "idle": [], "radio_opening": [], "own_queue": [tune("b", ME)]}.get(
        scene, [tune("b", 2), tune("c", ME)]
    )
    world = LiveWorld(
        (1, 2, 3),
        current=None if scene in ("no_song", "idle", "radio_opening") else "atual",
        requester=ME if who == "requester" else 2,
        queue=queue,
        staff={ME} if who == "staff" else (),
        movers={ME} if who == "mover" else (),
        dj_role={ME} if who == "dj_role" else (),
        restrict_mode=restricted,
        named_dj={ME} if who == "named" else set(),
        dj={ME} if who == "self_promoted" else set(),
        player_creator=ME if who == "creator" else None,
    )
    player = world.player
    player.played = deque([] if scene in ("nothing_before", "idle") else [tune("antes", 2)])
    if scene in ("radio", "radio_opening"):
        player.radio_mode = NS(name="Rádio", title="")
        world.pool.radio.jukebox = NS(view=lambda p: None, station_view=lambda p: None)
    if scene == "closed":
        player.votes = SongVotes("atual", closed=True)
    if who == "deafened":
        world.join(ME, deaf=True)
    return world


def scene_of(world):
    return snapshot.read_scene(resolve_call(world.pool, ME), {"djroles": ["777"]})


def me_of(world, uid=ME):
    scene = scene_of(world)
    return snapshot.me_section(scene, world.people[uid], others_in_queue=others_in_queue(world.player, uid))


def word(result):
    """A resposta do serviço nas palavras de ``me.can``."""
    if isinstance(result, Refused):
        return "direct" if result.code == "radio_confirm_required" else "no"
    return "vote" if isinstance(result, Voted) else "direct"


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize("scene", SCENES)
@pytest.mark.parametrize("who", ROLES)
async def test_me_can_says_what_the_service_answers(who, scene, restricted):
    can = me_of(world_as(who, scene, restricted))["can"]

    async def answer(op, *args):
        return await getattr(world_as(who, scene, restricted).do, op)(Actor(ME), *args)

    ends = {op: word(await answer(op)) for op in ("skip", "back", "stop")}
    assert {op: can[op] for op in ends} == ends
    if scene in ("song", "own_queue", "radio", "closed"):
        assert can["control"] is isinstance(await answer("volume", 50), Done)
        assert can["queue"] is isinstance(await answer("queue_jump", "b"), Done)


@pytest.mark.parametrize(
    ("restricted", "who", "add"), [(True, "nobody", "queue"), (True, "named", "queue"), (False, "nobody", "queue")]
)
async def test_who_may_add_songs(restricted, who, add):
    assert me_of(world_as(who, restricted=restricted))["can"]["add"] == add


async def test_the_requesters_stop_follows_the_queue():
    world = world_as("requester", "own_queue")
    before = me_of(world)["can"]["stop"]
    world.player.queue.append(tune("d", 2))

    assert (before, me_of(world)["can"]["stop"]) == ("direct", "vote")


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize("who", ROLES)
async def test_after_a_queue_change_me_can_still_says_what_the_service_answers(who, restricted):
    """A fila só da pessoa ganha a música de outra: ``can`` e o serviço mudam juntos (fila dos outros, pedir e parar)."""

    async def changed():
        world = world_as(who, "own_queue", restricted)
        world.join(4)
        world.player.named_dj.add(4)
        added = await world.service.enqueue(Actor(4, guild_id=1), [tune("d", 4)])
        assert isinstance(added, Done) and [track.unique_id for track in world.player.queue] == ["b", "d"]
        return world

    can = me_of(await changed())["can"]

    assert can["queue"] is isinstance(await (await changed()).service.queue_remove(Actor(ME), ["d"]), Done)
    asked = await (await changed()).service.enqueue(Actor(ME, guild_id=1), [tune("e", ME)], now=True)
    assert can["add"] == ("queue" if isinstance(asked, Done) else "no")
    assert can["queue"] is (isinstance(asked, Done) and asked.fields["placed"] == "now")
    assert can["stop"] == word(await (await changed()).do.stop(Actor(ME)))


async def test_votes_are_counts_and_each_person_sees_only_their_own():
    world = world_as("nobody")
    ballots = frozenset({Ballot(Action.SKIP, 2), Ballot(Action.STOP, 2), Ballot(Action.SKIP, 9)})
    world.player.votes = SongVotes("atual", ballots)

    common = snapshot.common_sections(world.pool, scene_of(world))

    assert common["vote"] == {"needed": 2, "skip": 1, "back": 0, "stop": 1}
    assert me_of(world)["voted"] == []
    assert me_of(world, 2)["voted"] == ["skip", "stop"]


async def test_reading_changes_nothing_in_the_player():
    world = world_as("nobody")
    world.player.votes = SongVotes("outra", frozenset({Ballot(Action.SKIP, 9)}))
    before = (set(world.player.dj), world.player.votes, world.player.queue.version)

    me_of(world)
    snapshot.common_sections(world.pool, scene_of(world))

    assert (world.player.dj, world.player.votes, world.player.queue.version) == before


# ------------------------------------------------------------------ textos e links (PT-30)

HOSTILE = "<img src=x onerror=alert(1)>\u202egpj.exe\u200b\n\x1b[31m @everyone \ud800" + "x" * 200


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("a\u2800\u3164\u115fb", "ab"),  # caracteres em branco
        ("a" + "\u0301" * 60 + "b", "a" + "\u0301" * 4 + "b"),  # marcas empilhadas
        ("\u3164" * 300 + "Nome", "Nome"),  # o que não aparece não gasta o limite
        ("Canção 日本語 🎵", "Canção 日本語 🎵"),
    ],
)
async def test_text_that_draws_nothing_or_over_the_neighbours_is_removed(raw, shown):
    assert snapshot.plain(raw) == shown


async def test_hostile_text_is_one_clean_line_within_the_limit():
    world = LiveWorld((1,), current=tune("a", title=HOSTILE, author=HOSTILE), queue=[tune("b", title=HOSTILE)])
    world.people[1].display_name = world.guild.name = world.channel.name = world.bot.user.name = HOSTILE
    scene = scene_of(world)

    sent = {**snapshot.common_sections(world.pool, scene), "queue": snapshot.queue_section(scene)}

    text = json.dumps(sent, ensure_ascii=False)
    text.encode("utf-8")
    assert not any(bad in text for bad in ("\u202e", "\u200b", "\\u001b", "\\n", "\ud800"))
    names = [sent["track"]["title"], sent["track"]["author"], sent["queue"]["items"][0]["title"]]
    names += [sent["call"]["guild"]["name"], sent["call"]["channel"]["name"]]
    assert all(0 < len(name) <= snapshot.TEXT_MAX for name in names)
    assert len(sent["track"]["requester"]["name"]) <= snapshot.NAME_MAX
    assert len(sent["bot"]["name"]) <= snapshot.NAME_MAX


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://open.spotify.com/track/1?x=1", True),
        ("http://example.com/a", False),
        ("javascript:alert(1)", False),
        ("https://user:pass@example.com/", False),
        ("https://example.com:8443/", False),
        ("https://127.0.0.1/stream", False),
        ("https://[::1]/stream", False),
        ("https://localhost/stream", False),
        ("https://ex\u0430mple.com/", False),
        ("https://example.com/\u202egpj", False),
        ("https://example.com/" + "a" * 500, False),
        ("https://[", False),
        (None, False),
    ],
)
async def test_only_a_plain_https_link_goes_out(url, ok):
    assert snapshot.safe_link(url) == (url if ok else None)


@pytest.mark.parametrize(
    ("uri", "url"),
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLsegredo", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        ("https://soundcloud.com/a/b?in=a/sets/segredo", "https://soundcloud.com/a/b"),
        ("https://soundcloud.com/a/b/s-x?in=a/sets/segredo", "https://soundcloud.com/a/b/s-x"),
        (
            "https://example.com/album&list=single/song.mp3?list=1",
            "https://example.com/album&list=single/song.mp3?list=1",
        ),
    ],
)
async def test_the_link_of_a_song_goes_without_the_list_it_was_opened_from(uri, url):
    assert snapshot.song_url(uri) == url


async def test_the_live_station_never_shows_the_local_address():
    live = tune("ao-vivo", title="relay", url="https://relay.example.com/token-secreto", stream=True)
    mark_live(live)
    world = LiveWorld((1,), current=live, radio_mode=NS(name="Rádio \\*Um\\*", title="Artista - Canção"))

    track = snapshot.track_section(scene_of(world))

    assert "token-secreto" not in json.dumps(track)
    assert (track["title"], track["author"], track["url"]) == ("Artista - Canção", "Rádio *Um*", None)
    assert (track["duration_ms"], track["stream"]) == (None, True)


async def test_songs_the_bot_picked_have_no_requester_and_who_left_the_server_keeps_the_id():
    world = LiveWorld((1,), current=tune("a", 901, autoplay=True), queue=[tune("b", 77)])
    scene = scene_of(world)

    assert snapshot.track_section(scene)["requester"] is None
    gone = snapshot.queue_section(scene)["items"][0]["requester"]
    assert gone == {"id": "77", "name": None, "avatar": None}


async def test_the_queue_goes_in_pages():
    world = LiveWorld((1,), queue=[tune(str(n)) for n in range(450)])

    page = snapshot.queue_section(scene_of(world), offset=400)

    assert (page["total"], page["offset"], len(page["items"]), page["items"][0]["id"]) == (450, 400, 50, "400")
    assert len(snapshot.queue_section(scene_of(world))["items"]) == snapshot.QUEUE_PAGE


async def test_the_real_track_classes_fit():
    info = {
        "title": "Real",
        "author": "Artista",
        "length": 1000,
        "identifier": "x",
        "isStream": False,
        "sourceName": "http",
    }
    real = LavalinkTrack("enc", info | {"uri": "https://example.com/a.mp3", "isSeekable": True}, requester=2)
    partial = PartialTrack(title="Parcial", author="Artista", uri="https://open.spotify.com/track/1", requester=2)
    world = LiveWorld((1, 2), current=real, queue=[partial])
    scene = scene_of(world)

    track, queued = snapshot.track_section(scene), snapshot.queue_section(scene)["items"][0]

    assert (track["title"], track["url"], track["has_cover"]) == ("Real", "https://example.com/a.mp3", False)
    assert (queued["title"], queued["requester"]["id"], queued["autoplay"]) == ("Parcial", "2", False)


# ------------------------------------------------------------------ relógio


@pytest.mark.parametrize(
    ("change", "same"),
    [
        ({}, True),
        ({"last_position": 11_400}, True),
        ({"last_position": 13_000}, False),
        ({"paused": True}, False),
        ({"filters": {"timescale": {"speed": 1.25, "pitch": 1.0, "rate": 1.0}}}, False),
    ],
)
async def test_the_clock_changes_only_when_the_screen_would_be_wrong(change, same):
    world = LiveWorld((1,), last_position=10_000)
    player, start = world.player, world.wall_ms
    shown = snapshot.clock_section(player, start)
    for name, value in change.items():
        setattr(player, name, value)

    assert snapshot.same_clock(shown, snapshot.clock_section(player, start + 5_000)) is same


async def test_the_clock_follows_the_filter_speed_and_stops_at_the_end():
    fast = {"timescale": {"speed": 1.5, "pitch": 1.0, "rate": 2.0}}
    world = LiveWorld((1,), last_position=10_000, filters=fast)

    clock = snapshot.clock_section(world.player, world.wall_ms + 1_000)
    end = snapshot.clock_section(world.player, world.wall_ms + 900_000)

    assert (clock["rate"], clock["position_ms"], end["position_ms"]) == (3.0, 13_000, 200_000)


@pytest.mark.parametrize("stream", [False, True])
async def test_the_clock_waits_where_the_song_starts_until_the_node_reports(stream):
    world = LiveWorld((1,), current=tune("a", stream=stream), last_position=7_000, last_update=0)

    clock = snapshot.clock_section(world.player, world.wall_ms)

    assert (clock["position_ms"], clock["at_ms"]) == (7_000, world.wall_ms)


async def test_the_scene_is_gone_with_the_gateway_down():
    world = world_as("nobody")
    call = resolve_call(world.pool, ME)
    world.gateway = False

    assert snapshot.read_scene(call, {}) is None
    assert look(call, ME) == "bot_unavailable"


@pytest.mark.parametrize(
    ("live", "station", "expected"),
    [
        ("0b8a2f9c-5f0a-4c55-9d2e-1f7a3c1b2d4e", None, ("live", "0b8a2f9c-5f0a-4c55-9d2e-1f7a3c1b2d4e")),
        ("a" * 24, None, ("live", None)),  # a estação do servidor
        ("g:lofi", None, ("live", None)),
        (None, "Rádio 24 h", ("station", None)),
        (None, None, None),
    ],
)
async def test_the_radio_says_which_station_of_the_directory_it_is(live, station, expected):
    world = LiveWorld((1,), radio_mode=NS(name="Rádio", title=""))
    on = {"name": "Rádio", "since": 1.0}
    world.pool.radio.jukebox = NS(
        view=lambda player: live and NS(**on, uuid=live, on_air=True, vote=None),
        station_view=lambda player: station and NS(**on, playing=True),
    )

    radio = snapshot.common_sections(world.pool, scene_of(world))["radio"]

    assert (radio and (radio["kind"], radio["station_id"])) == expected
