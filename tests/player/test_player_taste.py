"""O gosto da call no player: uma música pronta por vez, quando ela é jogada fora, e o que conta como recusa."""

import asyncio
from collections import deque
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from empiremuse.cogs.player_resume import PlayerSession
from empiremuse.music_cog.skip import SkipMixin
from empiremuse.player.results import Actor, Done
from empiremuse.rules.group_taste import Taste, seeds
from empiremuse.rules.song_names import song_key
from empiremuse.serialization import session
from empiremuse.utils.music.models import playback_steps
from empiremuse.utils.erasure import ErasureTombstones
from empiremuse.utils.music.models.next_song import FORGOTTEN, deezer_track, song_of
from empiremuse.utils.music.models.player_taste import apply_group_taste
from empiremuse.utils.music.models.player_autoqueue import PlayerAutoqueueMixin
from empiremuse.utils.music.models.player_state import PlayerStateMixin
from tests.support.formato_sessao import gravar, jogador_completo
from tests.support.player_world import BOT_ID, Player
from tests.support.taste_world import TasteWorld, artist_of, deezer_song, track

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

ME, OTHER, THIRD = (Actor(uid, guild_id=1) for uid in (1, 2, 3))
SIMILAR = {"Agora": ["A", "B", "C", "D", "E"], "Pedida": ["P1", "P2"]}


async def playing(requester=1, **kw):
    """Uma música começou com a fila vazia, e a próxima já foi escolhida."""
    world = TasteWorld(requester=requester, similar=SIMILAR, **kw)
    world.player.song_started(world.player.current)
    await world.settle()
    return world


def refused(world):
    return [entry.song.title for entry in world.player.taste.refused]


def is_gone(world, title):
    return song_key(NS(artist=artist_of(title), title=title)) in world.player.taste.gone


# ---------------------------------------------------------------------- a próxima


async def test_one_song_is_ready_while_the_song_plays_and_the_next_one_is_it():
    world = await playing()
    (ready,) = world.ready()

    assert ready in SIMILAR["Agora"]
    assert (await world.player.next_suggestion()).track.info["title"] == ready and world.ready() == []


@pytest.mark.parametrize("state", [{"autoplay": False}, {"loop": "current"}, {"radio_id": "r"}, {"station": NS()}])
async def test_nothing_is_chosen_when_the_autoplay_does_not_choose_the_next(state):
    world = TasteWorld(similar=SIMILAR)
    for name, value in state.items():
        setattr(world.player, name, value)
    world.player.song_started(world.player.current)
    await world.settle()

    assert world.ready() == [] and world.asked == []


async def test_in_the_24_7_mode_the_next_is_chosen_too_but_not_over_a_song_that_repeats():
    world = TasteWorld(similar=SIMILAR)
    world.player.autoplay, world.player.keep_connected = False, True
    world.player.current.info["extra"]["track_loops"] = 2
    world.player.song_started(world.player.current)
    await world.settle()
    assert world.ready() == []

    world.player.current.info["extra"]["track_loops"] = 0
    world.player.song_started(world.player.current)
    await world.settle()
    assert len(world.ready()) == 1


async def test_who_needs_the_next_waits_for_the_choice_in_progress():
    world = TasteWorld(similar=SIMILAR)
    world.gate.clear()
    world.player.song_started(world.player.current)
    world.player.prepare_suggestion()  # já há uma escolha
    waiting = asyncio.create_task(world.player.next_suggestion())
    await asyncio.sleep(0)
    world.gate.set()

    assert (await waiting).track.info["title"] in SIMILAR["Agora"]
    await world.settle()
    assert len(world.searched) == 1 and world.ready() == []


async def test_a_new_choice_stops_the_one_in_progress():
    world = TasteWorld(similar=SIMILAR)
    world.gate.clear()
    world.player.song_started(world.player.current)
    old = world.player._suggestion_task
    await asyncio.sleep(0)
    world.player.renew_suggestion()
    world.gate.set()
    await world.settle()

    assert old.cancelled() and len(world.ready()) == 1


async def test_the_song_that_starts_enters_the_memory_and_brings_the_next():
    world = TasteWorld(similar=SIMILAR, current=None)
    player, now = world.player, track("Agora", 1)
    player.play, player.invoke_np, player.process_hint = AsyncMock(), AsyncMock(), Mock()
    player.start_message_updater_task, player.auto_pause, player.controller_mode = Mock(), False, True
    player.is_last_message = lambda: True
    req = NS(track=now, encoded_track=None, force_np=False, inter=None, start_position=0, start_paused=False)

    await playback_steps._pn_start(player, req)
    await world.settle()

    assert [entry.song.title for entry in player.taste.asked] == ["Agora"] and len(world.ready()) == 1


async def test_the_end_of_the_player_forgets_the_taste_and_stops_the_choice():
    world = await playing()
    world.gate.clear()
    world.player.song_started(track("Pedida", 2))
    choosing = world.player._suggestion_task
    world.player.guild_id = 404
    world.player._last_guild = NS(me=None)
    for task in ("idle_task", "message_updater_task", "members_timeout_task"):
        setattr(world.player, task, None)

    await PlayerStateMixin.cleanup(world.player)
    await asyncio.wait({choosing})

    assert choosing.cancelled() and world.player.taste == Taste() and world.ready() == []


@pytest.mark.regression
async def test_turning_the_repeat_off_chooses_the_next():
    world = TasteWorld(similar=SIMILAR, dj_role={1})
    world.player.loop = "current"
    world.player.song_started(world.player.current)

    assert isinstance(await world.do.loop(ME, "off"), Done)
    await world.settle()

    assert len(world.ready()) == 1


async def test_the_queue_that_becomes_empty_chooses_the_next():
    world = TasteWorld(similar=SIMILAR, queue=[track("Pedida", 1)])
    world.player.song_started(world.player.current)
    assert world.ready() == [] and world.player._suggestion_task is None

    await world.do.queue_remove(ME, [world.player.queue[0].unique_id])
    await world.settle()

    assert len(world.ready()) == 1


async def test_a_request_throws_the_suggestion_away():
    world = await playing()

    assert isinstance(await world.do.enqueue(ME, [track("Pedida", 1)]), Done)

    assert world.ready() == [] and [t.title for t in world.player.queue] == ["Pedida"]


@pytest.mark.parametrize("moment", ["request", "radio", "closing", "another song"])
async def test_a_choice_that_became_old_is_not_queued(moment):
    world = TasteWorld(similar=SIMILAR)
    world.gate.clear()
    world.player.song_started(world.player.current)
    await asyncio.sleep(0)
    if moment == "request":
        world.player.queue.append(track("Pedida"))
    elif moment == "another song":
        world.player.current = track("Outra")
    else:
        setattr(world.player, "radio_mode" if moment == "radio" else "is_closing", NS(track=None))
    world.gate.set()
    await world.settle()

    assert world.ready() == []


async def test_a_request_during_the_choice_plays_first(monkeypatch):
    class WithQueue(Player):
        get_autoqueue_tracks = PlayerAutoqueueMixin.get_autoqueue_tracks

    world = TasteWorld(similar=SIMILAR, player=WithQueue)
    world.player.current = None
    world.gate.clear()
    req = NS(track=None)
    picking = asyncio.create_task(playback_steps._pn_next_track(world.player, req))
    for _ in range(3):
        await asyncio.sleep(0)
    world.player.queue.append(track("Pedida"))
    world.gate.set()

    assert await picking is False and req.track.title == "Pedida" and world.ready() == []


async def test_the_suggestion_that_did_not_play_is_not_drawn_again():
    world = await playing()
    first = (await world.player.next_suggestion()).track.info["title"]
    second = (await world.player.next_suggestion()).track.info["title"]

    assert is_gone(world, first) and second != first


@pytest.mark.regression
async def test_the_suggestion_that_the_resume_plays_is_not_taken_as_one_that_did_not_play():
    """PR 324 (CodeRabbit): a retomada sem música toca a sugestão entregue; a escolha seguinte a tirava do player como se não tivesse tocado."""
    world = await playing()
    player = world.player
    player.current = player.last_track = (await player.next_suggestion()).track
    player.song_resumed(player.current)
    await world.settle()

    await player.next_suggestion()

    assert not is_gone(world, player.current.info["title"])


async def test_who_asked_and_leaves_the_call_changes_the_next():
    world = await playing()
    world.player.song_started(track("Pedida", 2))
    await world.settle()
    world.player.queue_autoplay.clear()
    world.player.queue_autoplay.append(track("Velha", BOT_ID))
    cog = world.cog(SkipMixin)
    voice = {"deaf": False, "self_deaf": False}

    async def leaves(uid):
        member = world.people[uid]
        world.leave(uid)
        await SkipMixin.skip_vote_recount(cog, member, NS(channel=world.channel, **voice), NS(channel=None, **voice))
        await world.settle()

    await leaves(3)  # não pediu nada: a próxima é a mesma
    assert world.ready() == ["Velha"]
    await leaves(2)
    assert world.ready() and world.ready() != ["Velha"]


async def test_turning_the_autoplay_on_chooses_and_off_throws_away():
    world = await playing()

    await world.do.autoplay(ME, on=False)
    await world.settle()
    assert world.ready() == []
    await world.do.autoplay(ME, on=True)
    await world.settle()
    assert len(world.ready()) == 1


# ---------------------------------------------------------------------- recusas


async def skip_by_dj(world):
    await world.do.skip(ME)


async def skip_by_vote(world):
    for actor in (ME, OTHER):
        await world.do.vote_skip(actor)


@pytest.mark.parametrize(
    ("requester", "dj", "position", "leave", "counts"),
    [
        (2, {1}, 50_000, skip_by_dj, True),
        (BOT_ID, {1}, 50_000, skip_by_dj, True),
        (3, (), 50_000, skip_by_vote, True),
        (1, {1}, 50_000, skip_by_dj, False),  # a própria
        (2, {1}, 100_000, skip_by_dj, False),  # já na metade
    ],
    ids=["dj", "dj_on_autoplay", "vote", "own", "after_half"],
)
async def test_what_the_call_did_not_want_is_refused(requester, dj, position, leave, counts):
    world = await playing(requester, dj_role=dj)
    world.player.position = position

    await leave(world)

    assert "next" in world.player.done  # a música saiu nos cinco casos
    assert refused(world) == (["Agora"] if counts else [])
    assert (world.ready() == []) is counts  # a pronta foi escolhida a partir dela


@pytest.mark.regression
@pytest.mark.parametrize("leave", [skip_by_dj, skip_by_vote])
async def test_the_only_song_so_far_was_refused_and_the_autoplay_goes_on(leave):
    """As fontes e o Last.fm fora: ``tests/audio/test_autoplay_never_stops.py``."""
    world = await playing(2 if leave is skip_by_dj else 3, dj_role={1} if leave is skip_by_dj else ())
    world.player.played.append(world.player.current)  # o fim da música, que o player do teste não faz
    await leave(world)

    assert refused(world) == ["Agora"]
    assert (await world.player.next_suggestion()).track.info["title"] in SIMILAR["Agora"]


async def test_a_suggestion_taken_out_gives_way_to_another_and_does_not_return():
    world = await playing(dj_role={1})
    (first,), (title,) = world.player.queue_autoplay, world.ready()

    await world.do.queue_remove(ME, [first.unique_id])
    await world.settle()

    assert is_gone(world, title) and refused(world) == []
    assert world.ready() and world.ready() != [title]


async def test_jumping_to_the_suggestion_plays_it_and_refuses_nothing():
    world = await playing(2, dj_role={1})
    (ready,) = world.player.queue_autoplay

    assert isinstance(await world.do.queue_jump(ME, ready.unique_id), Done)

    assert world.player.current is ready and refused(world) == []


async def test_back_keeps_the_autoplay_song_for_after():
    world = await playing(BOT_ID, dj_role={1})
    world.player.played.append(track("Antes", 2))

    await world.do.back(ME)

    assert world.player.current.title == "Antes" and [t.title for t in world.player.queue] == ["Agora"]
    assert refused(world) == []


# ---------------------------------------------------------------------- memória


async def test_a_song_that_starts_again_counts_once_and_the_one_of_the_bot_is_not_taste():
    world = await playing()
    world.player.song_started(world.player.current)
    world.player.song_started(track("Sorteada", BOT_ID))

    assert [entry.song.title for entry in world.player.taste.asked] == ["Agora"]
    assert [song.title for song in world.player.taste.recent] == ["Agora", "Sorteada"]


async def test_the_erasure_of_a_person_takes_their_taste_and_chooses_again():
    world = await playing()
    world.player.song_started(track("Pedida", 2))
    await world.settle()

    world.service.forget_user(2)
    await world.settle()

    assert {entry.user_id for entry in world.player.taste.asked} == {1} and len(world.ready()) == 1


@pytest.mark.regression
async def test_erasure_clears_the_suggested_group_while_a_queued_song_prevents_a_new_choice():
    world = await playing()
    world.player.queue.append(track("Na fila", 2))
    assert world.player._suggested_for == {1}

    world.service.forget_user(1)

    assert not world.player._suggested_for


async def test_the_session_with_a_suggestion_is_read_by_the_schema_of_the_version_before():
    """O esquema não mudou: a versão anterior lê a sessão, com ``lastfm_artists`` vazio e uma sugestão na lista dela."""
    suggestion = deezer_track(TasteWorld().player, deezer_song("7")._replace(isrc="BRXXX8900001"))
    cog = PlayerSession.__new__(PlayerSession)
    cog.bot = TasteWorld().bot
    data = await gravar(cog, jogador_completo(queue_autoplay=deque([suggestion])))

    read = session.decode_session(session.encode_session(data))

    assert read["lastfm_artists"] == [] and [row["title"] for row in read["queue_autoplay"]] == ["7"]


@pytest.mark.regression
@pytest.mark.parametrize(
    ("before_read", "waited_s", "someone_else"),
    [(False, 0, False), (True, 0, False), (True, 601, True)],
    ids=["erased-after-the-read", "erased-at-boot-with-no-player", "erased-at-boot-tombstone-pruned"],
)
async def test_an_erasure_before_the_player_is_back_marks_what_the_session_brings_and_saves_it(
    before_read, waited_s, someone_else
):
    """S-56/S-57: o apagamento na subida, antes da leitura das sessões (sem player na memória), ou cuja sepultura caiu enquanto a retomada
    esperava um servidor de música, deixava as faixas da pessoa voltarem sem a marca; a marca de agora vai à sessão quando a retomada acaba."""
    world = TasteWorld(similar=SIMILAR)
    tombstones = ErasureTombstones(ttl_s=600, clock=lambda: world.now)
    cog = NS(
        bot=NS(
            pool=NS(
                process_track_cls=lambda items, playlists=None: (list(items), playlists),
                erasure_tombstones=tombstones,
            )
        )
    )
    data = {
        "queue": [track("Pedida", 2)],
        "played": [track("Antes", 2), track("Outra", 3)],
        "queue_autoplay": [],
        "failed_tracks": [],
    }
    if before_read:
        tombstones.mark(2)  # nenhum player na memória ainda: nada é marcado agora
    world.now += 1  # a sessão é lida
    if not before_read:
        tombstones.mark(2)
    world.now += waited_s  # a retomada esperou o servidor de música
    if someone_else:
        tombstones.mark(9)  # o apagamento de outra pessoa poda as sepulturas velhas
    saved = AsyncMock()
    world.bot.get_cog = lambda name: NS(save_info=saved) if name == "PlayerSession" else None
    world.player._session_resuming = True
    fresh = track("Nova", 2)  # pedida depois do apagamento, antes de a sessão antiga voltar
    world.player.queue.append(fresh)

    PlayerSession._restore_tracks(cog, world.player, data, radio_session=False)
    saved.assert_not_awaited()  # ainda retomando: grava quando a retomada acaba
    await PlayerStateMixin.end_session_resume(world.player)

    assert all(t.info["extra"][FORGOTTEN] for t in (*data["queue"], world.player.played[0]))
    assert FORGOTTEN not in fresh.info.get("extra", {})  # o pedido novo continua contando
    assert "extra" not in world.player.played[1].info or FORGOTTEN not in world.player.played[1].info["extra"]
    assert [e.user_id for e in world.player.taste.asked if e.user_id == 2] == []
    assert world.player._session_resuming is False
    saved.assert_awaited_once_with(world.player)


async def test_a_session_of_the_version_before_brings_the_taste_and_one_suggestion():
    world = TasteWorld(similar=SIMILAR)
    cog = NS(
        bot=NS(
            pool=NS(
                process_track_cls=lambda items, playlists=None: (list(items), playlists),
                erasure_tombstones=ErasureTombstones(),
            )
        )
    )
    data = {
        "queue": [],
        "played": [track("Antes", 2), track("Sorteada", BOT_ID)],
        "queue_autoplay": [track("Velha 1", BOT_ID), track("Velha 2", BOT_ID)],
        "failed_tracks": [],
        "lastfm_artists": ["Djavan"],
    }

    PlayerSession._restore_tracks(cog, world.player, data, radio_session=False)
    world.player.song_resumed(world.player.current)

    assert world.ready() == ["Velha 1"]
    assert [(e.song.title, e.user_id) for e in world.player.taste.asked] == [("Antes", 2), ("Agora", 1)]
    assert [song.title for song in world.player.taste.recent] == ["Antes", "Sorteada", "Agora"]


@pytest.mark.regression
@pytest.mark.parametrize("current", [track("Agora"), None])
async def test_the_resumed_song_enters_the_memory_and_a_session_without_one_does_not_break(current):
    resumed = Mock()
    node = NS(update_player=AsyncMock())
    player = NS(current=current, queue=deque(), autoplay=False, current_encoded="x", volume=100, filters={}, node=node)
    player.connect, player.guild, player.song_resumed, player.bot = AsyncMock(), NS(id=1), resumed, NS(pool=None)
    cog = NS(voice_check=AsyncMock())

    await PlayerSession.update_player(cog, player, NS(id=5), pause=False, position=0, has_members=True)

    node.update_player.assert_awaited_once()
    assert [call.args for call in resumed.call_args_list] == ([(current,)] if current else [])


# ---------------------------------------------------------------------- GROUP_TASTE


@pytest.mark.parametrize("group_taste", [False, True])
async def test_group_taste_off_keeps_nobody_and_starts_only_from_the_songs_that_played(group_taste):
    """Desligado até a Política de Privacidade falar dele: ninguém fica na memória e o pedido de uma pessoa não é ponto de partida."""
    world = TasteWorld(current="Pedida", requester=2, similar=SIMILAR, group_taste=group_taste)
    world.player.song_started(world.player.current)
    await world.settle()

    world.player.played.append(world.player.current)
    world.player.current = world.player.last_track = track("Agora", BOT_ID)
    world.player.song_started(world.player.current)
    await world.settle()

    player = world.player
    starts = [seed.song.title for seed in seeds(song_of(player.current), player.taste, player.people_here())]
    expected = ({2}, ["Agora", "Pedida"]) if group_taste else (set(), ["Agora"])
    assert ({entry.user_id for entry in player.taste.asked}, starts) == expected
    assert bool(world.player.asked_tracks) is group_taste


@pytest.mark.regression
async def test_turning_group_taste_off_forgets_the_requests_already_in_memory():
    """PR 324 (CodeRabbit): recarregar a configuração com ``GROUP_TASTE`` desligado deixava os pedidos de antes na memória."""
    world = TasteWorld(current="Pedida", requester=2, similar=SIMILAR)
    world.player.song_started(world.player.current)
    await world.settle()
    world.bot.music = NS(players={1: world.player})
    world.pool.get_all_bots = lambda: [world.bot]

    world.pool.config = {**world.pool.config, "GROUP_TASTE": False}
    apply_group_taste(world.pool)
    await world.settle()

    player = world.player
    assert (player.taste.asked, player.asked_tracks) == ((), {})
    assert [song.title for song in player.taste.recent] == ["Pedida"] and player._suggested_for == frozenset()


# ---------------------------------------------------------------------- apagamento e retomada


def advance(world, title, requester):
    world.player.played.append(world.player.current)
    world.player.current = world.player.last_track = track(title, requester)
    world.player.song_started(world.player.current)


@pytest.mark.regression
async def test_the_resume_does_not_bring_back_the_taste_of_who_erased_their_data():
    """PR 324 (CodeRabbit): a sessão gravada guarda quem pediu; a retomada refazia o gosto de quem já tinha apagado os dados."""
    world = TasteWorld(current="Pedida", requester=2, similar=SIMILAR)
    world.player.song_started(world.player.current)
    advance(world, "Agora", 2)
    world.service.forget_user(2)
    advance(world, "Depois", 2)  # um pedido feito depois do apagamento conta
    await world.settle()

    world.player.rebuild_taste(world.player.played)
    world.player.song_resumed(world.player.current)
    await world.settle()

    assert [(entry.song.title, entry.user_id) for entry in world.player.taste.asked] == [("Depois", 2)]
    assert [song.title for song in world.player.taste.recent] == ["Pedida", "Agora", "Depois"]


@pytest.mark.regression
async def test_erasure_restores_the_surviving_request_for_a_shared_song():
    world = TasteWorld()
    player = world.player
    first, second = track("Shared", 1), track("Shared", 2)
    player.autoplay = False
    player.rebuild_taste([first, second])
    world.service.forget_user(2)
    (survivor,) = player.asked_tracks.values()
    assert survivor is first


@pytest.mark.regression
async def test_erased_request_cannot_seed_the_reserve_from_history():
    from empiremuse.utils.music.models.next_song import _starts

    world = TasteWorld()
    player = world.player
    first, second = track("Survives", 1), track("Forgotten", 2)
    player.autoplay = False
    player.played.extend([first, second])
    player.rebuild_taste(player.played)
    world.service.forget_user(2)
    assert _starts(player, None) == [first]


@pytest.mark.regression
async def test_queued_requests_stay_playable_after_erasure_and_resume():
    from empiremuse.utils.client import BotPool
    from tests.support.formatos_reais import faixa_deezer

    world = TasteWorld(current=None)
    player = world.player
    player.autoplay = False
    played, pending, retry = [faixa_deezer(index, requester=2) for index in range(3)]
    other = faixa_deezer(3, requester=1)
    player.played.append(played)
    player.queue.extend([pending, other])
    player.failed_tracks.append(retry)
    player.rebuild_taste(player.played)
    world.service.forget_user(2)

    cog = PlayerSession.__new__(PlayerSession)
    cog.bot = world.bot
    saved = await gravar(
        cog,
        jogador_completo(
            current=None,
            queue=player.queue,
            played=player.played,
            failed_tracks=player.failed_tracks,
            queue_autoplay=[],
        ),
    )
    player.song_started(player.queue.popleft())
    assert not player.taste.asked

    restored = TasteWorld(current=None).player
    restored.autoplay = False
    cog.bot = NS(pool=BotPool.__new__(BotPool))
    cog.bot.pool.erasure_tombstones = (
        ErasureTombstones()
    )  # outro processo: a sepultura não existe mais, a marca vem da sessão
    PlayerSession._restore_tracks(
        cog, restored, session.decode_session(session.encode_session(saved)), radio_session=False
    )
    for item in restored.queue:
        restored.song_started(item)
    assert [entry.user_id for entry in restored.taste.asked] == [1]
    assert [song.title for song in restored.taste.recent] == [item.title for item in (played, pending, other, retry)]
