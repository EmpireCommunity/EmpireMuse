"""Modo rádio da Jukebox: um teste de regressão por caminho achado na revisão do PR 270 (T-J2A-FIX).

Crivo (MA1, MI1-MI3), Sentinela (Minor 1-4, S1-S7) e Alicerce (M1, m1-m5). Só fakes, relógio e espera injetados; ``tr`` devolve a chave.
"""

from __future__ import annotations

import asyncio
from collections import deque
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock

import disnake
import pytest

import empiremuse.wavelink as wavelink
from empiremuse.utils.erasure import ErasureTombstones
from empiremuse.cogs.music import Music
from empiremuse.music_cog import jukebox_steps, radio_guard
from empiremuse.music_cog.nodes import NodesMixin
from empiremuse.music_cog.radio_guard import RadioPass
from empiremuse.player.results import Done
from empiremuse.player.results import Refused as ServiceRefused
from empiremuse.player.track_queue import TrackQueue
from empiremuse.rules.radio_mode import LIVE_RETRY_S, SWITCH_COOLDOWN_S, VOTE_TTL_S, Decision
from empiremuse.rules.skip_vote import Action, Ballot, SongVotes
from empiremuse.rules.voice_status import voice_status_value
from empiremuse.utils.jukebox_panel import entry_for
from empiremuse.utils.music.converters import md_link
from empiremuse.utils.music.errors import GenericError, NoPlayer
from empiremuse.utils.music.live_mark import is_live, mark_live
from empiremuse.utils.music.models import event_steps, playback_steps
from empiremuse.utils.music.models.player import LavalinkPlayer
from empiremuse.utils.music.models.tracks import LavalinkTrack
from empiremuse.utils.radio.jukebox_radio import RadioMode, Refused
from tests.cogs.test_jukebox_radio_mode import (
    HOSTILE,
    OTHER,
    UUID,
    World,
    member,
    on_air,
    open_member_vote,
    run_retries,
    settle,
    station,
)
from tests.support.formato_sessao import gravar
from tests.support.formatos_reais import cog_de_sessoes, faixa_youtube, jogador_falso
from tests.support.player_world import Player as CallPlayer
from tests.support.player_world import World as PlayerWorld

RELAY_URL = "http://127.0.0.1:9/r/tok1"


def tr(key, **fields):
    return key


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


def live_track(n=0):
    track = faixa_youtube(n)
    track.info["uri"] = RELAY_URL  # o que importa: nada disto pode ser gravado nem reenviado
    mark_live(track)
    return track


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_song_that_starts_while_the_last_one_stops_does_not_play_until_the_live_opens(world):
    player = world.player(current="música")
    stop, opened_over = player.stop, []

    async def another_starts():
        player.stop = stop
        await stop()
        player.current = "outra"

    async def get_tracks(url, **kwargs):
        opened_over.append(player.current)
        return await type(world.node).get_tracks(world.node, url, **kwargs)

    player.stop, world.node.get_tracks = another_starts, get_tracks
    await world.radio.request_live(world.inter(world.members[10]), UUID)

    assert player.radio_mode is not None and opened_over == [None]


# ---------------------------------------------------------------------- MA1 / Minor 2: a marca sobrevive a ``radio_mode = None``


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_live_track_left_in_the_queue_after_radio_mode_ended_is_never_saved(tmp_path, monkeypatch):
    """Crivo MA1 (a): ⏮ em R deixava a faixa ao vivo na fila; ``save_info`` a gravava com o ``track.id`` (ficha do relay)."""
    monkeypatch.setenv("EMPIREMUSE_HOME", str(tmp_path))
    stale = live_track()
    player = jogador_falso(atual=faixa_youtube(1), fila=[stale], tocadas=[stale], falhas=[stale], radio_mode=None)
    data = await gravar(cog_de_sessoes(), player)
    assert "127.0.0.1" not in repr(data) and "/r/" not in repr(data)
    assert data["queue"] and all(t.get("uri") != RELAY_URL for t in data["queue"])  # a música atual fica


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_stale_live_track_popped_from_the_queue_never_plays_again():
    player = NS(queue=deque([live_track()]), radio_mode=None, radio_id=None, process_next=AsyncMock())
    req = NS(track=None, start_paused=False)
    assert await playback_steps._pn_next_track(player, req) is True
    assert req.track is None and not player.queue
    player.process_next.assert_awaited_once()


@pytest.mark.critical
@pytest.mark.parametrize(("live", "expected"), [(True, ""), (False, "https://www.youtube.com/results?search_query=x")])
def test_the_live_track_has_no_search_link_in_any_skin(live, expected):
    """Alicerce m4 / Crivo S2: as skins usam ``uri or search_uri``; a estação ao vivo não vira busca do YouTube."""
    track = NS(info={"extra": {}}, title="x")
    if live:
        mark_live(track)
    assert LavalinkTrack.search_uri.fget(track) == expected


# ---------------------------------------------------------------------- troca de nó em R (Minor 2, Alicerce m1)


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_node_change_never_resends_the_live_track_and_hands_over_to_the_controller(monkeypatch):
    """``/change_node``, perda do nó local e o recuo do ``update_player`` passam todos pelo ``change_node`` do player."""
    sent = []

    async def base_change_node(self, identifier=None):
        sent.append((identifier, self.current, self.current_encoded))

    monkeypatch.setattr(wavelink.Player, "change_node", base_change_node)
    player = LavalinkPlayer.__new__(LavalinkPlayer)
    mode = object()
    jukebox = NS(on_stream_lost=Mock())
    player.current, player.current_encoded, player.radio_mode = live_track(), "encoded-with-token", mode
    player.bot = NS(pool=NS(radio=NS(jukebox=jukebox)))
    await LavalinkPlayer.change_node(player, "REMOTE")
    assert sent == [("REMOTE", None, None)]
    jukebox.on_stream_lost.assert_called_once_with(player, mode)


@pytest.mark.critical
@pytest.mark.asyncio
async def test_the_change_node_command_is_refused_in_radio_mode():
    player = NS(radio_mode=object(), tr=tr, node=NS(identifier="LOCAL"), change_node=AsyncMock())
    bot = NS(music=NS(nodes={"REMOTE": object()}, players={1: player}))
    inter = NS(music_bot=bot, guild_id=1, response=NS(defer=AsyncMock()))
    with pytest.raises(GenericError) as error:
        await NodesMixin.change_node.callback(NS(), inter, "REMOTE")
    assert error.value.text == "jukebox.radio.no_change_node"
    player.change_node.assert_not_awaited()


def record_order(player, calls):
    stop, change = player.stop, player.change_node

    async def stop_then():
        calls.append("stop")
        await stop()

    async def change_then(identifier):
        calls.append(("change_node", identifier))
        await change(identifier)

    player.stop, player.change_node = stop_then, change_then


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_entering_radio_mode_stops_the_song_before_moving_to_the_local_node(world):
    player = world.player(current="música", creator=10)
    player.node = NS(identifier="REMOTE")
    calls = []
    record_order(player, calls)
    await world.radio.request_live(world.inter(world.members[10]), UUID)
    assert calls[:2] == ["stop", ("change_node", "LOCAL")]


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_retry_after_the_player_left_the_local_node_reopens_on_it(world):
    player = await on_air(world)
    player.node = NS(identifier="REMOTE")  # a perda do nó local levou o player a outro nó
    calls = []
    record_order(player, calls)
    world.radio.on_stream_lost(player)
    await settle()
    world.sleeper.release()
    await settle()
    assert player.node.identifier == "LOCAL" and player.radio_mode.token == "tok2"
    assert ("change_node", "LOCAL") in calls and world.node.loaded[-1] == world.relay.local_url("tok2")


# ---------------------------------------------------------------------- o player passa o modo que viu (Alicerce M1)


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_late_release_for_an_older_mode_never_drops_the_new_radio(world):
    player = await on_air(world)
    old = player.radio_mode
    world.clock.t += SWITCH_COOLDOWN_S
    await world.radio.request_live(world.inter(world.members[10]), OTHER)
    assert await world.radio.release(player, old) is False
    assert player.radio_mode.uuid == OTHER and "tok2" not in world.relay.revoked


@pytest.mark.critical
@pytest.mark.asyncio
async def test_the_real_release_leaves_radio_mode_and_revokes_the_token(world):
    player = await on_air(world)
    assert await world.radio.release(player, player.radio_mode) is True
    assert player.radio_mode is None and world.relay.revoked == ["tok1"]


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_next_track_does_nothing_while_the_radio_is_still_opening():
    """O ``process_next`` do ``/play`` concorrente durante a abertura não tira nada da fila nem pede ``release``."""
    opening = RadioMode(uuid="u", name="R", country="BR", starter_id=1, started_at=0.0)  # ``track`` ainda é None
    jukebox = NS(release=AsyncMock())
    player = NS(queue=deque(["música"]), radio_mode=opening, radio_id=None, bot=NS(pool=NS(radio=NS(jukebox=jukebox))))
    assert await playback_steps._pn_next_track(player, NS(track=None)) is True
    assert list(player.queue) == ["música"]
    jukebox.release.assert_not_awaited()


# ---------------------------------------------------------------------- queda presa à faixa de agora (Crivo MI2, Sentinela S7)


def event_world(sent):
    jukebox = NS(on_stream_lost=Mock())
    node = NS(identifier="LOCAL")
    mode = RadioMode(uuid="u", name="R", country="BR", starter_id=1, started_at=0.0, track=NS(id="new"))
    player = NS(radio_mode=mode, node=node, bot=NS(pool=NS(radio=NS(jukebox=jukebox))))
    event = wavelink.TrackEnd.__new__(wavelink.TrackEnd)
    event.node, event.reason, event.track = node, "FINISHED", sent
    return player, event, jukebox


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.parametrize(
    ("sent", "lost"), [("old", False), ({"encoded": "old"}, False), ("new", True), ({"encoded": "new"}, True)]
)
def test_a_late_end_of_the_old_stream_never_counts_as_a_drop_of_the_new_one(sent, lost):
    player, event, jukebox = event_world(sent)
    assert event_steps._he_jukebox_radio(player, event) is True  # consumido nos dois casos: nunca o caminho de música
    assert jukebox.on_stream_lost.call_count == int(lost)


@pytest.mark.critical
@pytest.mark.asyncio
async def test_a_drop_reported_for_an_older_mode_is_ignored(world):
    player = await on_air(world)
    world.radio.on_stream_lost(player, object())
    await settle()
    assert world.sleeper.calls == [] and player.radio_mode.token == "tok1"


# ---------------------------------------------------------------------- quem pediu está na call do player (Sentinela Minor 3)


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_request_from_another_call_on_the_same_bot_is_refused_and_changes_nothing(world):
    # o bot parecia livre quando o pedido chegou (fora de call), mas o pedido de outra call já o levou para a dela antes do lock
    world.guild.me.voice = None
    player = world.player(current="música", creator=99)
    player.channel_id = world.channel.id
    outsider = world.add(member(30, NS(id=51, members=[]), admin=True))
    with pytest.raises(Refused) as refused:
        await world.radio.request_live(world.inter(outsider), UUID)
    assert refused.value.key == "jukebox.radio.other_call"
    assert player.radio_mode is None and player.current == "música" and world.relay.registered == []


# ---------------------------------------------------------------------- caminhos de risco sem teste (Crivo MI3)


async def leave_vote(world, voters=3):
    world.members.clear()
    world.channel.members.clear()
    for i in range(voters):
        world.add(member(10 + i, world.channel))
    player = world.player(creator=99)
    await world.radio.request_live(world.inter(world.members[10]), UUID)  # ocioso: entra direto
    with pytest.raises(Refused) as refused:
        await world.radio.leave_for_music(world.members[10], player)
    assert refused.value.key == "jukebox.radio.vote.opened"
    assert refused.value.fields == {"channel": "<#60>", "seconds": 60}
    return player


@pytest.mark.critical
@pytest.mark.asyncio
async def test_a_passing_leave_vote_stops_the_radio_and_mentions_only_the_author(world):
    player = await leave_vote(world)
    key, _ = await world.radio.vote_click(world.inter(world.members[11]), player.radio_vote.nonce)
    assert key == "jukebox.radio.vote.counted"
    assert player.radio_mode is None and world.idle == [player] and world.relay.revoked == ["tok1"]
    closed = player.messages[0].edit.await_args.kwargs
    assert closed["content"] == "jukebox.radio.vote.passed_leave" and closed["components"] == []
    assert [u.id for u in closed["allowed_mentions"].users] == [10]


@pytest.mark.critical
@pytest.mark.asyncio
async def test_a_counted_vote_that_does_not_pass_updates_the_message_and_keeps_waiting(world):
    player = await leave_vote(world, voters=5)  # 5 humanos: precisa de 3
    vote = player.radio_vote
    key, _ = await world.radio.vote_click(world.inter(world.members[11]), vote.nonce)
    assert key == "jukebox.radio.vote.counted" and player.radio_vote is vote and player.radio_mode is not None
    edited = player.messages[0].edit.await_args.kwargs
    assert edited["components"] and vote.nonce in edited["components"][0].custom_id
    assert world.radio.view(player).vote.votes == 2


@pytest.mark.critical
@pytest.mark.asyncio
async def test_losing_premium_during_a_retry_stops_without_counting_against_the_station(world):
    player = await on_air(world)
    world.hub.premium.fresh = AsyncMock(return_value=None)  # Q4: o premium acabou com a rádio no ar
    world.radio.on_stream_lost(player)
    await run_retries(world)
    assert player.radio_mode is None and world.sleeper.calls == [LIVE_RETRY_S[0]]
    assert len(world.relay.registered) == 1  # nenhuma ficha nova sem premium
    assert world.hub.health.record_exhausted.await_count == 0


@pytest.mark.critical
@pytest.mark.asyncio
async def test_a_non_station_failure_while_opening_cleans_up_and_refuses(world):
    player = world.player(current="música", creator=10)
    player.node = NS(identifier="REMOTE")
    player.change_node = AsyncMock(side_effect=RuntimeError("lavalink"))
    with pytest.raises(Refused) as refused:
        await world.radio.request_live(world.inter(world.members[10]), UUID)
    assert refused.value.key == "radio.owner.unavailable"
    assert player.radio_mode is None and world.idle == [player] and world.relay.registered == []
    assert world.hub.health.record_exhausted.await_count == 0


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_destroying_the_player_while_the_radio_opens_never_idles_a_closed_player(world):
    """Alicerce m5: ``forget`` (sem lock) no meio do ``_start``; a abertura não chama ``go_idle`` num player fechado."""
    player = world.player(creator=10)
    player.node = NS(identifier="REMOTE")

    async def destroyed_while_moving(identifier):
        player.is_closing = True
        await world.radio.forget(player)

    player.change_node = destroyed_while_moving
    with pytest.raises(Refused):
        await world.radio.request_live(world.inter(world.members[10]), UUID)
    assert world.idle == [] and player.radio_mode is None and world.relay.registered == []


@pytest.mark.critical
@pytest.mark.asyncio
async def test_go_idle_does_nothing_on_a_closed_player():
    player = NS(is_closing=True, stop=AsyncMock())
    await playback_steps.go_idle(player)
    player.stop.assert_not_awaited()


@pytest.mark.critical
@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["enter", "leave"])
async def test_restricted_mode_refuses_a_member_in_the_controller(world, surface):
    world.add(member(11, world.channel))
    player = world.player(current=None if surface == "leave" else "música", creator=10, restrict=True)
    if surface == "leave":
        await world.radio.request_live(world.inter(world.members[10]), UUID)  # ocioso: entra direto em R
        call = world.radio.leave_for_music(world.members[11], player)
    else:
        call = world.radio.request_live(world.inter(world.members[11]), UUID)
    with pytest.raises(Refused) as refused:
        await call
    assert refused.value.key == "jukebox.radio.restricted" and player.radio_vote is None


@pytest.mark.critical
@pytest.mark.asyncio
async def test_a_deafened_author_cannot_open_a_vote(world):
    """Sentinela S6: quem não vota também não abre voto (o mesmo ``voter_ok``), recusado antes do diretório (S2)."""
    world.add(member(11, world.channel))
    world.add(member(12, world.channel))
    world.player(current="música", creator=99)
    world.members[10].voice.self_deaf = True
    with pytest.raises(Refused) as refused:
        await world.radio.request_live(world.inter(world.members[10]), UUID)
    assert refused.value.key == "jukebox.radio.vote.not_eligible"
    world.hub.directory.by_uuid_strict.assert_not_awaited()


@pytest.mark.critical
@pytest.mark.asyncio
async def test_a_failing_vote_effect_still_closes_the_message(world):
    """Sentinela S1: banco fora na passagem do voto; a mensagem fecha mesmo assim, sem botão."""
    from empiremuse.utils.radio.premium import RadioUnavailable

    player = await leave_vote(world)
    world.radio._to_idle = AsyncMock(side_effect=RadioUnavailable())
    await world.radio.vote_click(world.inter(world.members[11]), player.radio_vote.nonce)
    closed = player.messages[0].edit.await_args.kwargs
    assert closed["content"] == "jukebox.radio.vote.failed" and closed["components"] == []


# ---------------------------------------------------------------------- a visão imutável (Alicerce m3, §1.5.1)


@pytest.mark.critical
@pytest.mark.asyncio
async def test_the_view_has_no_token_nor_local_url_and_follows_the_quorum(world):
    assert world.radio.view(world.player(creator=99)) is None
    player = await leave_vote(world)
    view = world.radio.view(player)
    assert "tok1" not in repr(view) and "127.0.0.1" not in repr(view) and "/r/" not in repr(view)
    assert (view.vote.votes, view.vote.needed) == (1, 2)
    world.channel.members.remove(world.members[12])  # alguém saiu da call
    view = world.radio.view(player)
    assert (view.vote.votes, view.vote.needed) == (1, 1)


# ---------------------------------------------------------------------- 11.1 (MJ1) nos destinos que faltavam (Sentinela Minor 4)


@pytest.mark.critical
@pytest.mark.asyncio
async def test_a_hostile_station_and_title_stay_inert_in_skins_voice_status_and_the_panel(world):
    world.hub.directory.fresh_for_play = AsyncMock(return_value=station(name=HOSTILE))
    world.node.get_tracks = AsyncMock(side_effect=lambda url, **kw: [faixa_youtube(0)])
    player = await on_air(world)
    world.relay.on_title["tok1"](HOSTILE)
    track = player.radio_mode.track
    assert is_live(track)
    skin = md_link(track.single_title, track.uri or track.search_uri)  # o título de todas as skins de hoje
    status = voice_status_value(track.single_title) + voice_status_value(track.authors_string)
    voice = NS(
        name="call", guild=NS(default_role=None), permissions_for=lambda role: NS(view_channel=True, connect=True)
    )
    player.guild.me.voice = NS(channel=voice)
    player.current, player.paused = track, False
    entry = entry_for(NS(user=NS(display_name="bot", id=1)), player)
    panel = md_link(entry.title, entry.url)
    assert entry.url is None
    for text in (skin, status, panel):
        assert "@everyone" not in text and "<@&" not in text and "](" not in text
        assert "discord.gg/" not in text and "127.0.0.1" not in text and "‮" not in text


# ---------------------------------------------------------------------- o passo de confirmação do pedido em R (Bússola §2, desvio 4)


NO_APPROVAL = NS(needs_approval=AsyncMock(return_value=False))


def confirm_world(preview, *, radio=True):
    jukebox = NS(
        leave_preview=(
            AsyncMock(side_effect=preview) if isinstance(preview, Exception) else AsyncMock(return_value=preview)
        ),
        view=lambda player: NS(name="Rádio"),
        leave_for_music=AsyncMock(),
    )
    player = NS(
        radio_mode=object() if radio else None,
        radio_epoch=1,
        is_closing=False,
        tr=tr,
        guild=NS(id=1, get_member=lambda i: None),
    )
    player.bot = NS(user=NS(id=900), music=NS(players={1: player}))  # o player vivo da guild
    sent = NS(edit=AsyncMock())
    inter = NS(id=555, author=NS(id=10), message=NS(reply=AsyncMock(return_value=sent)))  # prefixo: resposta à mensagem
    return NS(radio=NS(jukebox=jukebox), player_control=NO_APPROVAL), player, inter, sent


def click(choice, author=10):
    return NS(
        data=NS(custom_id=f"jukebox_radio_leave:555:{choice}"),
        author=NS(id=author),
        response=NS(edit_message=AsyncMock()),
        edit_original_message=AsyncMock(),
    )


def answered(answer):
    async def wait_for(event, *, timeout, check):
        assert event == "button_click" and timeout == radio_guard.CONFIRM_TIMEOUT_S
        assert not check(click("go", author=99))  # só o autor responde [s3]
        if answer is None:
            raise asyncio.TimeoutError
        assert check(answer)
        return answer

    return wait_for


@pytest.mark.critical
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("preview", "choice", "closing"),
    [
        (Decision.DIRECT, "go", None),
        (Decision.VOTE, "vote", None),
        (Decision.DIRECT, "cancel", "jukebox.radio.leave.cancelled"),
        (Decision.DIRECT, None, "jukebox.radio.leave.timeout"),
    ],
)
async def test_the_confirmation_step_only_asks_and_the_radio_goes_on(preview, choice, closing):
    pool, player, inter, sent = confirm_world(preview)
    answer = click(choice) if choice else None
    result = await radio_guard.confirm_leave_radio(pool, None, inter, player, wait_for=answered(answer))
    assert result == (RadioPass(1, answer) if closing is None else None)
    pool.radio.jukebox.leave_for_music.assert_not_awaited()
    buttons = inter.message.reply.await_args.kwargs["components"]
    assert [b.custom_id.rsplit(":", 1)[-1] for b in buttons] == ["vote" if preview is Decision.VOTE else "go", "cancel"]
    assert all(UUID not in b.custom_id for b in buttons)  # o alvo nunca vai no botão
    edit = sent.edit if answer is None else answer.edit_original_message
    assert [call.kwargs for call in edit.await_args_list] == (
        [{"content": closing, "components": []}] if closing else []  # confirmado: o passo espera o que o pedido fizer
    )


@pytest.mark.critical
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "after", "accepted", "closing"),
    [
        (Done("x", "1.1", fields={"placed": "queue"}), {"radio_mode": None}, True, "jukebox.radio.leave.stopped"),
        (ServiceRefused("radio_active", {"reason": "vote_opened"}), {}, False, "jukebox.radio.vote.opened"),
        (ServiceRefused("busy"), {}, None, "jukebox.radio.leave.cancelled"),
        (ServiceRefused("no_player"), {"radio_mode": None, "is_closing": True}, None, "jukebox.radio.player_closed"),
        (RuntimeError("nó fora"), {}, None, "jukebox.radio.leave.cancelled"),
    ],
    ids=["entered", "vote", "refused", "player_closed", "failed"],
)
async def test_the_confirmation_step_closes_with_what_the_request_did(result, after, accepted, closing):
    _, player, inter, _ = confirm_world(Decision.DIRECT)
    player.text_channel, answer = NS(id=60), click("go")

    async def enqueue(actor, tracks, *, leave_radio, radio_epoch, radio_player, request, announce):
        assert (leave_radio, radio_epoch, request) == (True, 1, 555)
        for name, value in after.items():
            setattr(player, name, value)
        if isinstance(result, Exception):
            raise result
        return result

    asked = radio_guard.enqueue_songs(
        NS(enqueue=enqueue), None, inter, player, RadioPass(1, answer), [], announce=AsyncMock()
    )
    if accepted is None:
        inter.author.mention = "<@10>"
        with pytest.raises((GenericError, NoPlayer, RuntimeError)):
            await asked
    else:
        assert await asked is accepted
    assert answer.edit_original_message.await_args.kwargs == {"content": closing, "components": []}


@pytest.mark.critical
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal", ["jukebox.radio.restricted", "jukebox.radio.vote.running", "jukebox.radio.vote.cooldown"]
)
async def test_direct_refusals_skip_the_confirmation(refusal):
    pool, player, inter, _ = confirm_world(Refused(refusal))
    with pytest.raises(GenericError) as error:
        await radio_guard.confirm_leave_radio(pool, None, inter, player, wait_for=answered(None))
    assert error.value.text == refusal
    inter.message.reply.assert_not_awaited()


@pytest.mark.critical
@pytest.mark.asyncio
async def test_outside_radio_mode_the_request_goes_on_untouched():
    pool, player, inter, _ = confirm_world(Decision.DIRECT, radio=False)
    assert await radio_guard.confirm_leave_radio(pool, None, inter, player, wait_for=answered(None)) == RadioPass(1)
    inter.message.reply.assert_not_awaited()


@pytest.mark.critical
@pytest.mark.asyncio
async def test_the_radio_already_off_at_the_click_lets_the_request_go_on():
    pool, player, inter, _ = confirm_world(Decision.DIRECT)
    player.is_closing, player.guild.id = False, 1
    player.bot = NS(music=NS(players={1: player}))  # o mesmo player, ainda vivo
    answer = click("go")

    async def wait_for(event, *, timeout, check):
        player.radio_mode = None  # a rádio caiu enquanto o autor decidia
        return answer

    assert await radio_guard.confirm_leave_radio(pool, None, inter, player, wait_for=wait_for) == RadioPass(1)
    pool.radio.jukebox.leave_for_music.assert_not_awaited()
    assert answer.edit_original_message.await_args.kwargs["content"] == "jukebox.radio.leave.already_off"


@pytest.mark.critical
@pytest.mark.asyncio
async def test_a_slash_request_gets_the_confirmation_as_an_ephemeral_followup():
    pool, player, _, _ = confirm_world(Decision.DIRECT)
    inter = MagicMock(spec=disnake.ApplicationCommandInteraction)
    inter.id, inter.author = 555, NS(id=10)
    inter.response.is_done.return_value = True
    inter.followup.send = AsyncMock(return_value=NS(edit=AsyncMock()))
    await radio_guard.confirm_leave_radio(pool, None, inter, player, wait_for=answered(click("cancel")))
    assert inter.followup.send.await_args.kwargs["ephemeral"] is True


@pytest.mark.critical
@pytest.mark.asyncio
@pytest.mark.parametrize(("clicker", "answer"), [(99, "jukebox.radio.leave.not_author"), (10, None)])
async def test_someone_else_clicking_the_public_prefix_reply_gets_an_ephemeral_refusal(clicker, answer):
    radio_guard._PENDING["777"] = (10, float("inf"))
    stray = NS(data=NS(custom_id="jukebox_radio_leave:777:go"), author=NS(id=clicker), send=AsyncMock())
    try:
        assert await radio_guard.answer_stray_click(stray, AsyncMock(return_value=tr)) is (answer is not None)
    finally:
        radio_guard._PENDING.pop("777", None)
    if answer is None:
        stray.send.assert_not_awaited()  # o clique do autor é do ``wait_for``
    else:
        stray.send.assert_awaited_once_with(answer, ephemeral=True)


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_jukebox_channel_request_in_radio_mode_stops_at_the_gate_after_the_search(monkeypatch):
    """Sentinela Minor 1 + Alicerce N-m1: o pedido digitado no canal da Jukebox passa pela porta do modo rádio, DEPOIS da busca (a rádio só
    para quando a faixa já foi achada) e logo antes de enfileirar."""
    voice = NS(id=5)
    guild = NS(id=1, get_channel=lambda i: voice, me=NS(voice=NS(channel=voice)))
    player = NS(
        radio_mode=object(), radio_epoch=3, message=NS(jump_url="https://discord.com/channels/1/2/3"), queue=deque()
    )
    order = []
    preparing = NS(mark=lambda marked, request: order.append((marked is player, request)))
    cog = NS(
        bot=NS(
            get_guild=lambda i: guild,
            get_channel=lambda i: None,
            music=NS(players={1: player}),
            pool=NS(player_control=NS(preparing=preparing)),
            get_color=lambda m: 0,
        ),
        get_tracks=AsyncMock(side_effect=lambda *a, **k: order.append("search") or ([faixa_youtube(1)], None)),
        check_player_queue=AsyncMock(side_effect=lambda author, bot, gid, tracks: tracks),
    )
    message = NS(id=77, guild=guild, author=NS(voice=NS(channel=voice)), channel=NS(), content="música")
    req = NS(
        data={"check_other_bots_in_vc": False},
        message=message,
        source=None,
        text_channel=NS(id=9),
        destroy_message=None,
        stopped=False,
        radio_pass=None,
        reader=None,
    )
    monkeypatch.setattr(jukebox_steps, "can_connect", lambda **kw: None)
    monkeypatch.setattr(jukebox_steps, "check_player_perm", AsyncMock())

    async def gate(*args, **kwargs):
        order.append("gate")

    monkeypatch.setattr(jukebox_steps, "confirm_leave_radio", gate)
    await jukebox_steps._pr_checks(cog, req)
    assert order == [(True, 77), "search", "gate"] and req.stopped is True and not player.queue


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["reader", None])
async def test_the_jukebox_channel_confirmation_waits_on_the_bot_that_read_the_message(monkeypatch, reader):
    """CodeRabbit (jukebox_steps.py:128): com outro bot executando, o clique na resposta chega ao bot leitor; esperar no executor expirava."""
    executor, reading = NS(name="executor", pool=NS()), NS(name="reader")
    player = NS(radio_mode=object(), radio_epoch=1, is_connected=True)
    seen = []

    async def gate(pool, bot, message, p):
        seen.append(bot)

    monkeypatch.setattr(jukebox_steps, "confirm_leave_radio", gate)
    cog = NS(bot=executor)
    req = NS(message=NS(), reader=reading if reader else None, stopped=False, radio_pass=None)
    await jukebox_steps._pr_gate(cog, req, player)
    assert seen == [reading if reader else executor] and req.stopped is True


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["single", "playlist"])
async def test_a_radio_transition_after_the_jukebox_gate_drops_the_song_with_the_notice(step):
    """Alicerce N-m1 (11.4): um DJ ligou a rádio entre a porta e o enfileirar; a música não entra e quem pediu é avisado."""
    call = PlayerWorld(people=2, radio_mode=object(), radio_epoch=2)
    track = faixa_youtube(1)
    req = NS(
        cleanup=False,
        message=NS(guild=call.guild, channel=NS(), author=call.people[1]),
        player=call.player,
        tracks=[track] if step == "single" else NS(tracks=[track]),
        attachment=None,
        radio_pass=RadioPass(1),  # o epoch de quando ela respondeu; agora é 2
    )
    with pytest.raises(GenericError) as error:
        await jukebox_steps._pr_enqueue(call.cog(Music), req)
    assert error.value.text == call.player.tr("jukebox.radio.discarded") and not call.player.queue


@pytest.mark.critical
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("who", "humans", "expected"),
    [
        ("creator", 3, Decision.DIRECT),
        ("member", 1, Decision.DIRECT),
        ("member", 3, Decision.VOTE),
        ("outside", 3, None),
    ],
)
async def test_the_leave_preview_only_picks_the_confirmation_text(world, who, humans, expected):
    """A prévia escolhe a variante (A = parar e tocar, B = abrir votação) sem efeito nenhum; fora de R não há passo."""
    world.members.clear()
    world.channel.members.clear()
    for i in range(humans):
        world.add(member(10 + i, world.channel))
    player = world.player(creator=10)
    if who != "outside":
        await world.radio.request_live(world.inter(world.members[10]), UUID)
    someone = world.members[10] if who == "creator" else world.members[10 + humans - 1]
    if who == "member":
        player.player_creator = 99
    assert await world.radio.leave_preview(someone, player) is expected
    assert player.radio_vote is None and world.relay.revoked == []


@pytest.mark.critical
@pytest.mark.asyncio
@pytest.mark.parametrize(("creator", "busy", "warns"), [(99, True, True), (10, True, True), (99, False, False)])
async def test_the_vote_warning_shows_only_when_the_click_would_open_a_vote(world, creator, busy, warns):
    world.add(member(11, world.channel))
    world.add(member(12, world.channel))
    player = world.player(current="música" if busy else None, creator=creator)
    assert await world.radio.live_preview(world.members[10], player) is warns
    assert await world.radio.live_preview(world.members[10], None) is False


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["readd", "embed_enqueue", "embed_forceplay", "embed_playlist"])
async def test_readd_and_embed_requests_in_radio_mode_stop_at_the_gate(monkeypatch, surface):
    """Sentinela Minor 1 + Alicerce N-m1: ``/readd`` e os botões do embed (adicionar, tocar agora, playlist) passam pela porta; no embed,
    depois da busca e logo antes de enfileirar. O ⏮ está em ``test_back_in_radio_mode_stops_at_the_gate``."""
    from empiremuse.music_cog import controller_embed, queue_edit
    from empiremuse.music_cog.queue_edit import QueueEditMixin
    from empiremuse.utils.others import PlayerControls

    live = live_track()
    player = NS(
        radio_mode=object(),
        current=live,
        queue=deque(),
        played=deque([faixa_youtube(1)]),
        failed_tracks=deque(),
        tr=tr,
        node=None,
        keep_connected=False,
    )
    player.seek, player.process_next = AsyncMock(), AsyncMock()
    bot = NS(music=NS(players={1: player}), pool=NS(), bot_ready=True, is_ready=lambda: True)
    order = []

    async def gate(*args, **kwargs):
        order.append("gate")

    inter = NS(music_bot=bot, guild_id=1, guild=NS(id=1), author=NS(id=10, mention="<@10>"))
    cog = NS(bot=bot)
    if surface == "readd":
        monkeypatch.setattr(queue_edit, "confirm_leave_radio", gate)
        await QueueEditMixin.readd_songs.callback(cog, inter)
    else:
        monkeypatch.setattr(controller_embed, "confirm_leave_radio", gate)
        found = [faixa_youtube(2)] if surface != "embed_playlist" else NS(tracks=[faixa_youtube(2)])
        cog.get_tracks = AsyncMock(side_effect=lambda *a, **k: order.append("search") or (found, None))
        cog.check_player_queue = AsyncMock(side_effect=lambda *a, tracks=None, **k: tracks)
        cog.check_stage_title = AsyncMock()
        bot.pool = NS(
            enqueue_track_embed_cooldown=NS(get_bucket=lambda i: NS(update_rate_limit=lambda: None)),
            enqueue_playlist_embed_cooldown=NS(get_bucket=lambda i: NS(update_rate_limit=lambda: None)),
        )
        control = {
            "embed_enqueue": PlayerControls.embed_enqueue_track,
            "embed_forceplay": PlayerControls.embed_forceplay,
            "embed_playlist": PlayerControls.embed_enqueue_playlist,
        }[surface]
        req = NS(
            author=inter.author,
            bot=bot,
            channel=NS(guild=NS()),
            control=control,
            interaction=inter,
            node=None,
            player=player,
            seek_status=False,
            track=[],
            url="https://example.com/x",
            vc_id=5,
        )
        await (
            controller_embed._pc_embed_playlist if surface == "embed_playlist" else controller_embed._pc_embed_track
        )(cog, req)
        assert order == ["search", "gate"]  # a porta vem depois da busca, logo antes de enfileirar
    assert order[-1] == "gate"
    assert list(player.queue) == [] and len(player.played) == 1 and player.current is live
    player.process_next.assert_not_awaited()


# ---------------------------------------------------------------------- segunda rodada da revisão (T-J2A-FIX2)


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_confirmation_waits_on_the_client_that_received_the_request_not_on_the_player_bot():
    """Crivo MA-N1: no pool, o bot do player não recebe o clique; esperar nele fazia o passo sempre expirar."""
    pool, player, inter, _ = confirm_world(Decision.DIRECT)
    click_seen = click("go")
    receiving = NS(wait_for=AsyncMock(return_value=click_seen))
    player_bot = NS(wait_for=AsyncMock(side_effect=AssertionError("o bot do player nunca recebe o clique")))
    inter.bot = receiving
    assert await radio_guard.confirm_leave_radio(pool, player_bot, inter, player) == RadioPass(
        1, click_seen
    )  # sem ``wait_for`` injetado
    receiving.wait_for.assert_awaited_once()
    player_bot.wait_for.assert_not_awaited()


@pytest.mark.critical
@pytest.mark.asyncio
async def test_a_jukebox_channel_message_waits_on_the_cog_bot():
    pool, player, inter, _ = confirm_world(Decision.DIRECT)  # a mensagem do canal não tem ``.bot``
    cog_bot = NS(wait_for=AsyncMock(return_value=click("cancel")))
    assert await radio_guard.confirm_leave_radio(pool, cog_bot, inter, player) is None
    cog_bot.wait_for.assert_awaited_once()


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.parametrize(("resolved", "expected"), [(None, False), ("music", False), ("radio", True)])
def test_play_defers_ephemerally_when_the_request_lands_in_radio_mode(monkeypatch, resolved, expected):
    """Crivo MI-N1: a 1ª resposta herda a visibilidade do ``defer``; em R o ``/play`` adia efêmero e o passo sai só para o autor."""
    from empiremuse.utils.music import checks

    found = None if resolved is None else (NS(), NS(radio_mode=object() if resolved == "radio" else None))
    monkeypatch.setattr(checks, "resolve_player", lambda pool, guild_id, member: found)
    assert radio_guard.radio_mode_request(NS(), NS(guild_id=1, author=NS(id=10))) is expected


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize("in_radio", [True, False])
async def test_play_defers_with_the_visibility_the_radio_mode_asks_for(monkeypatch, in_radio):
    """CodeRabbit (teste :789): o predicado sozinho não prova nada; o ``defer`` do ``/play`` usa o resultado (efêmero só em R)."""
    from empiremuse.music_cog import play_command
    from empiremuse.music_cog.play_command import PlayCommandMixin

    monkeypatch.setattr(play_command, "radio_mode_request", lambda pool, inter: in_radio)
    guild = NS(id=1, get_member=lambda i: NS(id=i))
    bot = NS(get_data=AsyncMock(return_value={}))
    inter = NS(
        music_bot=bot, music_guild=guild, author=NS(id=10), response=NS(is_done=lambda: False, defer=AsyncMock())
    )
    cog = NS(bot=NS(pool=NS()), is_jukebox_channel=AsyncMock(return_value=False))
    req = NS(inter=inter, mix=None)
    await PlayCommandMixin._play_prepare(cog, req)
    inter.response.defer.assert_awaited_once_with(ephemeral=True if in_radio else False, with_message=True)
    assert req.ephemeral is (True if in_radio else False)


@pytest.mark.critical
@pytest.mark.asyncio
async def test_a_closed_confirmation_is_forgotten_right_after_the_grace():
    """Sentinela N2: o registro dos passos não cresce sem limite."""
    clock = NS(t=100.0)
    pool, player, inter, _ = confirm_world(Decision.DIRECT)
    await radio_guard.confirm_leave_radio(
        pool, None, inter, player, wait_for=answered(click("cancel")), clock=lambda: clock.t
    )
    assert radio_guard._PENDING["555"] == (10, 100.0 + radio_guard.CLOSED_GRACE_S)
    assert radio_guard.pending_author("555", now=100.0 + radio_guard.CLOSED_GRACE_S + 1) is None
    assert "555" not in radio_guard._PENDING


@pytest.mark.critical
@pytest.mark.asyncio
async def test_the_radio_gone_with_the_player_destroyed_during_the_wait_does_not_let_the_request_go_on():
    pool, player, inter, _ = confirm_world(Decision.DIRECT)
    player.is_closing = False
    player.bot = NS(music=NS(players={}))  # o player foi destruído e tirado do bot nos 45 s
    player.guild.id = 1
    answer = click("go")

    async def wait_for(event, *, timeout, check):
        player.radio_mode = None
        return answer

    assert await radio_guard.confirm_leave_radio(pool, None, inter, player, wait_for=wait_for) is None
    assert answer.edit_original_message.await_args.kwargs["content"] == "jukebox.radio.player_closed"


def real_confirm(world):
    """O passo de confirmação com o controlador de verdade (prévia, porta e lock reais)."""
    return NS(radio=NS(jukebox=world.radio), player_control=NO_APPROVAL)


def prefix_request(world, someone, request_id=555):
    sent = NS(edit=AsyncMock())
    return NS(id=request_id, author=someone, message=NS(reply=AsyncMock(return_value=sent)), guild_id=world.guild.id)


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_dj_who_left_the_call_before_clicking_cannot_stop_the_radio(world):
    """Sentinela N1 + N4: a prévia diz DIRECT; o DJ sai da call nos 45 s; a porta é refeita no pedido e recusa, e a rádio segue."""
    player = await on_air(world)
    dj = world.members[10]  # criador do player: DJ
    answer = click("go")

    async def wait_for(event, *, timeout, check):
        dj.voice = None  # saiu da call antes de clicar
        return answer

    await radio_guard.confirm_leave_radio(
        real_confirm(world), None, prefix_request(world, dj), player, wait_for=wait_for
    )
    with pytest.raises(Refused) as refused:
        await world.radio.leave_for_music(dj, player)
    assert refused.value.key == "player.you_must_join_a_voice_2"
    assert player.radio_mode is not None and world.relay.revoked == []


@pytest.mark.critical
@pytest.mark.asyncio
async def test_a_vote_preview_that_passes_at_the_click_stops_the_radio_and_the_request_goes_on(world):
    """N4 / Bússola §2.8: a prévia era VOTE (precisava de 2); dois saíram da call antes do clique; a porta, refeita, passa no ato."""
    world.members.clear()
    world.channel.members.clear()
    for i in range(3):
        world.add(member(10 + i, world.channel))
    player = world.player(creator=99)
    await world.radio.request_live(world.inter(world.members[10]), UUID)
    request = prefix_request(world, world.members[10])
    answer = click("vote")

    async def wait_for(event, *, timeout, check):
        for i in (11, 12):
            world.channel.members.remove(world.members[i])
        return answer

    assert await radio_guard.confirm_leave_radio(real_confirm(world), None, request, player, wait_for=wait_for)
    await world.radio.leave_for_music(world.members[10], player)
    assert request.message.reply.await_args.kwargs["components"][0].custom_id.endswith(":vote")  # variante B
    assert player.radio_mode is None and world.relay.revoked == ["tok1"]


@pytest.mark.critical
@pytest.mark.asyncio
async def test_a_hostile_station_and_title_stay_inert_in_the_stage_topic(world):
    """Sentinela Minor 4 / N4: o tópico de palco usa o mesmo valor guardado da faixa ao vivo."""
    from empiremuse.utils.music.models.player_voice import PlayerVoiceMixin

    world.hub.directory.fresh_for_play = AsyncMock(return_value=station(name=HOSTILE))
    world.node.get_tracks = AsyncMock(side_effect=lambda url, **kw: [faixa_youtube(0)])
    player = await on_air(world)
    world.relay.on_title["tok1"](HOSTILE)
    stage = NS(
        current=player.radio_mode.track,
        guild=NS(get_member=lambda i: None),
        auto_pause=False,
        paused=False,
        position=0,
        stage_title_template="{track.title} · {track.author}",
        bot=world.bot,
    )
    text = PlayerVoiceMixin._voice_status_text(stage, stage=True)
    assert "@everyone" not in text and "<@&" not in text and "](" not in text and "discord.gg/" not in text
    assert "127.0.0.1" not in text and "/r/" not in text and "‮" not in text


def radio_call(*, played=1, **kw):
    """A call no modo rádio com o ⏮ de um DJ (pessoa 1, cargo DJ) e a faixa ao vivo tocando."""
    from tests.support.player_world import World, song

    world = World(people=2, current=None, dj_role={1}, **kw)
    player = world.player
    live = song("ao-vivo", requester=900)
    mark_live(live)
    player.current = player.last_track = live
    player.played.extend(song(f"antes{n}", 2) for n in range(played))
    player.radio_mode = object()

    async def leave(player, still_valid):
        player.done.append("radio_off")
        player.radio_mode = player.current = player.last_track = None

    world.pool.radio.jukebox = NS(leave_for_back=leave)
    return world


async def press_back(world, monkeypatch, ask):
    from empiremuse.music_cog import skip
    from empiremuse.music_cog.skip import SkipMixin

    monkeypatch.setattr(skip, "ask_leave_radio", ask)
    await SkipMixin.back.callback(world.cog(SkipMixin), world.inter(1))


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [False, True])
async def test_back_in_radio_mode_stops_the_radio_only_after_the_dj_confirms(monkeypatch, confirmed):
    """O passo só pergunta: recusado, nada muda; confirmado, a rádio para e a anterior toca na mesma ação, sem a ao vivo voltar à fila."""
    world = radio_call()
    live, previous = world.player.current, world.player.played[-1]
    ask = AsyncMock(return_value=confirmed)
    await press_back(world, monkeypatch, ask)
    ask.assert_awaited_once()
    assert world.player.done == (["radio_off", "next"] if confirmed else [])
    assert world.player.current is (previous if confirmed else live)
    assert not any(is_live(t) for t in world.player.queue)


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_confirmation_of_back_does_not_stop_the_radio_of_another_player(monkeypatch):
    world = radio_call()
    asked = world.player

    async def ask(*_, **__):
        other = world.player = world.bot.music.players[1] = CallPlayer(world, asked.current, [], radio_mode=object())
        other.queue = TrackQueue(epoch=2)
        other.played.append(asked.played[-1])
        return True

    with pytest.raises(GenericError) as error:
        await press_back(world, monkeypatch, ask)
    assert error.value.text == asked.tr("player.control.queue_changed")
    assert world.player is not asked and world.player.done == [] and world.player.radio_mode is not None


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["antes do pedido", "durante a confirmação"])
async def test_back_with_nothing_to_play_refuses_and_the_radio_goes_on(monkeypatch, lost):
    """CodeRabbit (skip.py:285): em R o histórico pode estar vazio, no pedido ou depois do passo; o pedido não para a rádio por nada."""
    world = radio_call(played=int(lost != "antes do pedido"))

    async def ask(*args, **kwargs):
        world.player.played.clear()
        return True

    with pytest.raises(GenericError) as error:
        await press_back(world, monkeypatch, ask)
    assert error.value.text == world.player.tr("legacy.queue.no_played")
    assert world.player.done == [] and world.player.radio_mode is not None


@pytest.mark.critical
@pytest.mark.asyncio
async def test_asking_to_leave_the_radio_leaves_it_playing(monkeypatch):
    """``ask_leave_radio`` não passa pela porta da rádio nem a para: só o clique do autor em confirmar devolve ``True``."""
    monkeypatch.setattr(radio_guard, "_send", AsyncMock(return_value=NS(edit=AsyncMock())))
    author = NS(id=10)
    player = NS(tr=tr, guild=NS(get_member=lambda uid: author), radio_mode=object())
    pool = NS(radio=NS(jukebox=NS(view=lambda player: None)))  # sem ``leave_preview`` nem ``leave_for_music``
    for choice, expected in (("cancel", False), ("go", True)):
        click = NS(
            author=author,
            data=NS(custom_id=f"jbx:7:{choice}"),
            response=NS(edit_message=AsyncMock()),
            edit_original_message=AsyncMock(),
        )
        wait_for = AsyncMock(return_value=click)
        assert (
            await radio_guard.ask_leave_radio(pool, NS(), NS(id=7, author=author), player, wait_for=wait_for)
            is expected
        )
    assert player.radio_mode is not None


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize("during_the_stop", [False, True])
@pytest.mark.parametrize("loaded", [False, True])
@pytest.mark.parametrize("change", ["to_songs", "to_radio"])
async def test_votes_given_on_a_radio_do_not_follow_to_what_plays_next(world, change, loaded, during_the_stop):
    """Também os que chegam enquanto o Lavalink para o que tocava."""
    player = await on_air(world)
    player.current = NS(unique_id="ao-vivo", info={"extra": {}})
    votes = SongVotes("ao-vivo" if loaded else "", frozenset({Ballot(Action.STOP, 10)}))
    if during_the_stop:
        stop = player.stop

        async def slow_stop():
            player.votes = votes
            await stop()

        player.stop = slow_stop
    else:
        player.votes = votes
    if change == "to_songs":
        await world.radio.leave_for_back(player)
    else:
        world.clock.t += 60
        await world.radio.request_live(world.inter(world.members[10]), OTHER)
    assert player.votes == SongVotes()


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["to_idle", "to_songs", "to_radio"])
async def test_the_live_end_during_the_vote_message_edit_starts_nothing(world, change):
    """O fim do ao vivo chega enquanto o Discord fecha a mensagem do voto: o que tocava já parou, e nada começa no lugar."""
    player = await leave_vote(world)
    player.current = live = player.radio_mode.track
    started, edited, answer = [], asyncio.Event(), asyncio.Event()

    async def slow_edit(**_):
        if player.current is live and player.radio_mode is None:
            started.append("autoplay")  # fora do modo rádio, o fim da faixa que ainda toca segue o caminho de música
        edited.set()
        await answer.wait()

    player.messages[0].edit = AsyncMock(side_effect=slow_edit)
    dj = world.add(member(20, world.channel, admin=True))
    world.clock.t += SWITCH_COOLDOWN_S
    run = {
        "to_idle": lambda: world.radio.leave(dj, player),
        "to_songs": lambda: world.radio.leave_for_music(dj, player),
        "to_radio": lambda: world.radio.request_live(world.inter(dj), OTHER),
    }[change]
    change_task = asyncio.create_task(run())
    await asyncio.wait_for(edited.wait(), 5)
    await settle()
    assert player.stopped == 1 and started == [] and world.relay.revoked == ["tok1"]
    assert change_task.done()  # a transição não espera o Discord
    answer.set()
    await change_task
    assert player.radio_vote is None and player.messages[0].edit.await_args.kwargs["components"] == []


@pytest.mark.critical
@pytest.mark.asyncio
async def test_the_back_already_decided_leaves_the_radio_without_another_gate(world):
    player = await on_air(world)
    await world.radio.leave_for_back(player)
    assert player.radio_mode is None and world.relay.revoked == ["tok1"] and player.last_track is None
    await world.radio.leave_for_back(player)  # já fora do modo rádio: nada
    assert world.relay.revoked == ["tok1"]


@pytest.mark.critical
@pytest.mark.asyncio
async def test_the_rpc_is_not_sent_for_a_live_track_even_after_radio_mode_ended():
    """Alicerce N-s4: na janela entre sair de R e o ``stop()``, a marca da faixa segura o RPC como as outras saídas."""
    from empiremuse.utils.music.models.player_state import PlayerStateMixin

    sent = await rpc_sent(live_track(), radio_mode=None)
    assert sent == []
    # o mesmo dublê manda a música comum
    assert [op for op, _ in await rpc_sent(faixa_youtube(1), radio_mode=None)] == ["update"]


async def rpc_sent(current, *, radio_mode, close=False):
    """O ``process_rpc`` real num player de verdade o bastante (aberto, com destinatário explícito e envio esperado): o que foi enviado."""
    from empiremuse.utils.music.models.player_state import PlayerStateMixin

    player = MagicMock()
    player.radio_id, player.radio_mode, player.current, player.is_closing = None, radio_mode, current, False
    player.bot.user.id = 900
    sent = []
    player._send_rpc_data = AsyncMock(side_effect=lambda users, stats: sent.append((stats["op"], users)))
    await PlayerStateMixin.process_rpc(player, close=close, users=[10], wait=True)
    return sent


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_closing_the_player_in_radio_mode_still_clears_the_rpc_presence():
    """CodeRabbit (player_state.py:164): o ``close`` não leva faixa; barrado em R, a presença da música de antes ficava no aplicativo."""
    assert await rpc_sent(live_track(), radio_mode=object(), close=True) == [("close", [10])]
    assert await rpc_sent(live_track(), radio_mode=object()) == []


# ---------------------------------------------------------------------- revisão do delta (T-J2A-FIX3)


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["embed_enqueue_track", "embed_forceplay"])
@pytest.mark.parametrize("passes", [False, True])
async def test_an_embed_track_found_in_the_history_leaves_it_only_after_the_gate_passes(monkeypatch, control, passes):
    """Crivo MI-D1: a faixa achada em ``played`` só sai de lá depois da porta; um pedido que para na porta não muda o histórico."""
    from empiremuse.music_cog import controller_embed
    from empiremuse.utils.others import PlayerControls

    old = faixa_youtube(1)
    call = PlayerWorld(people=2, dj_role={1})
    player, inter = call.player, call.inter(1)
    player.played.append(old)
    monkeypatch.setattr(
        controller_embed, "confirm_leave_radio", AsyncMock(return_value=RadioPass() if passes else None)
    )
    cog = call.cog(Music)
    cog.check_player_queue = AsyncMock()
    cog.get_tracks = AsyncMock(side_effect=AssertionError("a faixa veio do histórico, sem busca"))
    req = NS(
        author=inter.author,
        bot=call.bot,
        channel=NS(guild=call.guild),
        control=getattr(PlayerControls, control),
        interaction=inter,
        node=None,
        player=player,
        url=old.uri,
        vc_id=50,
    )
    await controller_embed._pc_embed_find_track(cog, req)
    assert list(player.played) == [old]  # só procurou
    await controller_embed._pc_embed_track(cog, req)
    assert list(player.played) == ([] if passes else [old])
    placed = [track.unique_id for track in (player.current, *player.queue) if track is not None]
    assert (old.unique_id in placed) is passes


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_radio_that_replaced_the_confirmed_one_goes_on(world):
    """Crivo MI-D2 (11.4): outra rádio começou enquanto o pedido esperava o lock; ela não para por quem confirmou a anterior."""
    player = await on_air(world)
    await world.radio.leave_for_music(world.members[10], player, still_valid=lambda: False)
    assert player.radio_mode is not None and world.relay.revoked == []


# ---------------------------------------------------------------------- tópicos do CodeRabbit no PR 270 (T-J2A-CR)


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_player_destroyed_while_the_directory_answers_never_gets_a_radio_mode(world):
    """CodeRabbit (jukebox_radio.py:322): ``forget`` roda sem o lock durante o ``fresh_for_play``; o modo novo não pode ser instalado depois."""
    player = world.player()

    async def fresh(uuid):
        player.is_closing = True
        await world.radio.forget(player)
        return station(uuid)

    world.hub.directory.fresh_for_play.side_effect = fresh
    with pytest.raises(Refused) as refused:
        await world.radio.request_live(world.inter(world.members[10]), UUID)
    assert refused.value.key == "jukebox.radio.player_closed"
    assert player.radio_mode is None and world.relay.registered == []


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_cancelled_opening_leaves_radio_mode_and_revokes_the_token(world):
    """CodeRabbit (jukebox_radio.py:355): o cancelamento no meio da abertura não deixa o modo instalado sem fluxo, e segue propagando."""
    player = world.player()

    async def cancelled(token, timeout):
        raise asyncio.CancelledError

    world.relay.wait_flowing = cancelled
    with pytest.raises(asyncio.CancelledError):
        await world.radio.request_live(world.inter(world.members[10]), UUID)
    assert player.radio_mode is None and world.relay.revoked == ["tok1"]


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_cancelled_vote_message_does_not_leave_a_blocking_vote(world):
    """CodeRabbit (jukebox_radio.py:642): sem mensagem nem prazo, o voto cancelado não bloqueia o próximo pedido."""
    world.members.clear()
    world.channel.members.clear()
    for i in range(3):
        world.add(member(10 + i, world.channel))
    player = world.player(current="música", queue=["fila"], creator=99)
    player.text_channel.send = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await world.radio.request_live(world.inter(world.members[10]), UUID)
    assert player.radio_vote is None


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_vote_click_served_after_the_deadline_does_not_count(world):
    """CodeRabbit (jukebox_radio.py:689): o clique que esperou o lock além dos 60 s não dá o quórum fora do prazo."""
    player = await open_member_vote(world, voters=3)
    vote = player.radio_vote
    world.clock.t += VOTE_TTL_S
    key, _ = await world.radio.vote_click(world.inter(world.members[11]), vote.nonce)
    assert key == "jukebox.radio.vote.over"
    assert vote.voters == {10} and player.radio_mode is None


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_successful_resume_cancels_the_pending_retry(world):
    """CodeRabbit (jukebox_radio.py:804): a volta pendente acordava depois da retomada e abria um segundo fluxo, perdendo a ficha anterior."""
    player = await on_air(world)
    world.radio.on_stream_lost(player)
    await settle()  # a volta está dormindo o 1º recuo
    retry = player.radio_mode.retry_task
    await world.radio.resume_live(player)
    await settle()
    # Crivo S1: uma queda logo depois arma uma volta nova, não vê a cancelada "em curso"
    assert player.radio_mode.retry_task is None
    world.sleeper.release()
    await settle()
    assert retry.cancelled()
    assert [token for _, token in world.relay.registered] == ["tok1", "tok2"]
    assert player.radio_mode.token == "tok2" and player.radio_mode.on_air


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_new_attempt_revokes_the_previous_relay_token_before_opening(world):
    """Crivo S2 e Sentinela S2 (revisão 4 do PR 270): a nova tentativa nunca deixa dois fluxos no mesmo modo; a ficha anterior cai antes."""
    player = await on_air(world)
    mode = player.radio_mode
    async with player.radio_lock:
        assert await world.radio._reopen(player, mode)
    assert world.relay.revoked == ["tok1"] and mode.token == "tok2"


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_drop_while_the_stream_opens_is_not_marked_on_air(world):
    """CodeRabbit (jukebox_radio.py:779): a queda durante a espera do áudio não deixa a rádio "no ar" sem fluxo; a ficha é revogada."""
    player = world.player()

    async def drops(token, timeout):
        world.radio.on_stream_lost(player, player.radio_mode)
        return True

    world.relay.wait_flowing = drops
    with pytest.raises(Refused):
        await world.radio.request_live(world.inter(world.members[10]), UUID)
    assert player.radio_mode is None and world.relay.revoked == ["tok1"]


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_failed_node_change_still_hands_the_live_stream_over_to_the_controller(monkeypatch):
    """CodeRabbit (player.py:293): a troca de nó que falha já tirou a faixa ao vivo; sem o aviso, a nova tentativa nunca o daria."""

    async def failing_change_node(self, identifier=None):
        raise RuntimeError("nó fora")

    monkeypatch.setattr(wavelink.Player, "change_node", failing_change_node)
    player = LavalinkPlayer.__new__(LavalinkPlayer)
    mode, jukebox = object(), NS(on_stream_lost=Mock())
    player.current, player.current_encoded, player.radio_mode = live_track(), "encoded-with-token", mode
    player.bot = NS(pool=NS(radio=NS(jukebox=jukebox)))
    with pytest.raises(RuntimeError):
        await LavalinkPlayer.change_node(player, "REMOTE")
    assert player.current is None
    jukebox.on_stream_lost.assert_called_once_with(player, mode)


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_session_saved_in_radio_mode_is_marked_and_the_mark_survives_the_schema(tmp_path, monkeypatch):
    """CodeRabbit (player_resume.py:213): a sessão gravada em R precisa dizer isso, senão a retomada não distingue um player ocioso."""
    from empiremuse.serialization.session import decode_session, encode_session

    monkeypatch.setenv("EMPIREMUSE_HOME", str(tmp_path))
    player = jogador_falso(atual=live_track(), fila=[], tocadas=[faixa_youtube(1)], falhas=[], radio_mode=object())
    data = await gravar(cog_de_sessoes(), player)
    assert data["radio_session"] is True and data["autoplay"] == player.autoplay
    assert decode_session(encode_session(data))["radio_session"] is True


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize("version", [3, 4])
async def test_resuming_a_radio_session_never_calls_the_autoplay(monkeypatch, version):
    from empiremuse.cogs.player_resume import PlayerSession

    idle = AsyncMock()
    monkeypatch.setattr(playback_steps, "go_idle", idle)
    player = NS(
        autoplay=True,
        keep_connected=True,
        node=NS(version=version, update_player=AsyncMock()),
        invoke_np=AsyncMock(),
        current=None,
        queue=deque(),
        volume=100,
        filters={},
        guild=NS(id=1),
        connect=AsyncMock(),
        get_autoqueue_tracks=AsyncMock(),
    )

    async def next_track(**kwargs):
        await playback_steps._pn_next_track(player, NS(**kwargs))

    player.process_next = next_track
    cog = PlayerSession.__new__(PlayerSession)
    cog.voice_check = AsyncMock()
    await cog._start_resumed(player, NS(id=2), False, 0, True, radio_session=True)
    idle.assert_awaited_once_with(player, start_paused=False)
    player.get_autoqueue_tracks.assert_not_awaited()
    assert player.autoplay and player.keep_connected


class Song(str):
    requester = 1


def resumed_player(**kwargs):
    fields = dict(queue=deque(), played=deque(), queue_autoplay=deque(), failed_tracks=deque(), keep_connected=False)
    fields["rebuild_taste"] = lambda tracks: None
    return NS(**{**fields, **kwargs})


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.parametrize(("radio_session", "queue", "failed"), [(True, [], ["falhou"]), (False, ["falhou"], [])])
def test_a_radio_session_does_not_queue_the_tracks_that_failed_before_the_radio(radio_session, queue, failed):
    """Crivo Minor 1 (revisão 4 do PR 270): ``failed_tracks`` sempre ia para a fila, e a sessão gravada em R voltava tocando a que falhou."""
    from empiremuse.cogs.player_resume import PlayerSession

    cog = NS(
        bot=NS(
            pool=NS(
                process_track_cls=lambda items, playlists=None: ([Song(item) for item in items], playlists),
                erasure_tombstones=ErasureTombstones(),
            )
        )
    )
    player = resumed_player()
    data = {"queue": [], "played": ["tocada"], "queue_autoplay": [], "failed_tracks": ["falhou"]}
    PlayerSession._restore_tracks(cog, player, data, radio_session=radio_session)
    assert list(player.queue) == queue and list(player.failed_tracks) == failed and list(player.played) == ["tocada"]


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.parametrize(("radio_session", "queue"), [(True, []), (False, ["falhou"])])
def test_a_radio_session_kept_connected_does_not_requeue_the_history(radio_session, queue):
    """Crivo Minor 1 (revisão 4 do PR 270): com ``keep_connected`` e a fila vazia, a sessão gravada em R punha o histórico de antes da rádio na fila."""
    from empiremuse.cogs.player_resume import PlayerSession

    player = resumed_player(keep_connected=True, played=deque(["tocada"]), failed_tracks=deque(["falhou"]))
    PlayerSession._refill_kept_connected(player, radio_session=radio_session)
    assert list(player.queue) == queue


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_chosen_station_warning_reads_the_vote_preview_at_that_moment(world):
    """CodeRabbit (controller_dispatch.py:484): a prévia da votação era lida ao abrir o seletor; música iniciada depois não mostrava o aviso."""
    from empiremuse.music_cog.controller_dispatch import live_warning

    world.add(member(11, world.channel))
    world.add(member(12, world.channel))
    player = world.player(creator=99)  # quem abre não é DJ; 3 humanos na call
    hub = NS(jukebox=world.radio)
    author = world.members[10]
    assert await live_warning(world.pool, hub, tr, world.guild.id, author) == ""  # ocioso: toca direto, sem aviso
    player.current = "música"  # outro membro começou música enquanto ele navegava
    lines = (await live_warning(world.pool, hub, tr, world.guild.id, author)).split("\n")
    assert len(lines) == 2 and lines[-1] == "jukebox.radio.warn.vote"


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_readd_with_nothing_to_play_refuses_before_stopping_the_radio(monkeypatch):
    """CodeRabbit (queue_edit.py:148): em R o histórico pode estar vazio; o pedido não para a rádio por nada."""
    from empiremuse.music_cog import queue_edit
    from empiremuse.music_cog.queue_edit import QueueEditMixin

    player = NS(radio_mode=object(), current=live_track(), queue=deque(), played=deque(), failed_tracks=deque())
    player.keep_connected, player.seek = False, AsyncMock()
    bot = NS(music=NS(players={1: player}), pool=NS())
    gate = AsyncMock(return_value=True)
    module, command = queue_edit, QueueEditMixin.readd_songs
    monkeypatch.setattr(module, "confirm_leave_radio", gate)
    monkeypatch.setattr(module, "guild_text", AsyncMock(side_effect=lambda bot, guild, key, **kw: key))
    inter = NS(music_bot=bot, guild_id=1, guild=NS(id=1), author=NS(id=10, mention="<@10>"))
    with pytest.raises(GenericError) as error:
        await command.callback(NS(bot=bot), inter)
    assert error.value.text == "legacy.queue.no_played"
    gate.assert_not_awaited()
    player.seek.assert_not_awaited()


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_radio_opened_during_go_idle_gets_no_idle_timer():
    """CodeRabbit (playback_steps.py:103): ``release`` solta o lock antes de ``go_idle``; uma rádio que abre durante o ``stop`` não pode
    herdar o temporizador de ociosidade."""
    player = NS(is_closing=False, radio_mode=None, idle_task=None, current=object())

    async def stop():
        player.radio_mode = object()  # outra pessoa abriu uma rádio enquanto o player parava

    player.stop = stop
    await playback_steps.go_idle(player)
    assert player.idle_task is None


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_song_of_the_old_mode_never_plays_over_a_radio_opened_while_release_waited():
    """CodeRabbit (playback_steps.py:138): ``release`` recusou porque outro modo abriu; a música tirada da fila no modo antigo não toca."""
    old = RadioMode(uuid="u", name="R", country="BR", starter_id=1, started_at=0.0)
    old.track = live_track()
    new = RadioMode(uuid="v", name="S", country="BR", starter_id=2, started_at=1.0)
    player = NS(queue=deque([faixa_youtube(1)]), radio_mode=old, radio_id=None)

    async def release(p, mode):
        p.radio_mode = new  # ``_start`` de outra pessoa instalou o modo novo enquanto esta chamada esperava o lock
        return False

    player.bot = NS(pool=NS(radio=NS(jukebox=NS(release=release))))
    req = NS(track=None)
    assert await playback_steps._pn_next_track(player, req) is True
    assert req.track is None and player.radio_mode is new


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_jukebox_channel_hands_the_reader_bot_to_a_different_executor(monkeypatch):
    """Crivo Minor 2 (revisão 4 do PR 270): sem ``reader`` o pedido chegava ao executor sem o bot que leu a mensagem, e a confirmação de
    sair da rádio esperava o clique no executor, que nunca o recebe (MA-N1)."""
    from tests.cogs.test_mensagens_sem_excecao import montar_pedido

    classe, reader_cog, ctx, message, _, _ = montar_pedido(monkeypatch, None)
    executor = NS(parse_jukebox_request=AsyncMock())  # outro bot toca: o leitor só repassa o pedido
    reader_cog.jukebox_executor = AsyncMock(return_value=executor)
    await classe.on_jukebox_message(reader_cog, ctx, message)
    assert executor.parse_jukebox_request.await_args.kwargs["reader"] is reader_cog.bot


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_vote_given_while_the_radio_changes_does_not_stay_for_the_new_one(world):
    """Com a rádio de antes ainda abrindo não há música a parar: o voto que chega nas esperas da troca cai com ela."""
    player = await on_air(world)
    player.current, revoke = None, world.relay.revoke

    async def slow_revoke(token):
        player.votes = SongVotes("", frozenset({Ballot(Action.STOP, 10)}))
        await revoke(token)

    world.relay.revoke = slow_revoke
    world.clock.t += 60
    await world.radio.request_live(world.inter(world.members[10]), OTHER)
    assert player.radio_mode.uuid == OTHER and player.votes == SongVotes()


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["leave", "stop"])
async def test_a_song_added_while_the_radio_ends_plays_instead_of_being_lost(world, monkeypatch, during):
    """A saída da rádio espera o relay e o Lavalink; a música que entra nesse meio não some com a fila nem deixa o player ocioso."""
    player = await on_air(world)
    player.queue.append("sobra")
    where = (world.relay, "revoke") if during == "leave" else (player, "stop")
    works = getattr(*where)

    async def with_a_song(*args):
        monkeypatch.setattr(*where, works)
        player.queue.append("pedida")
        await works(*args)

    monkeypatch.setattr(*where, with_a_song)
    await world.radio.leave(world.members[10], player)

    assert (player.radio_mode, player.current, list(player.queue)) == (None, "pedida", [])


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_song_that_is_still_loading_counts_as_a_song_for_the_radio(world):
    for uid in (11, 12):
        world.add(member(uid, world.channel))
    player = world.player(creator=99)
    player.locked = True
    await world.radio.request_live(world.inter(world.members[10]), UUID)
    assert player.radio_mode is None and player.radio_vote is not None


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["FINISHED", "STOPPED"])
async def test_the_end_of_the_live_track_while_stopping_the_radio_never_starts_a_song(reason):
    """ "Parar a rádio": ``radio_mode`` já é ``None`` e o ``stop`` ainda espera; o fim do ao vivo que chega aí não puxa a próxima música."""
    live = live_track()
    node = NS(identifier="LOCAL")
    player = NS(
        node=node,
        current=live,
        last_track=live,
        radio_mode=None,
        station=None,
        network_paused=False,
        locked=False,
        queue=deque(["música"]),
        bot=NS(dispatch=Mock()),
        process_next=AsyncMock(),
        track_end=AsyncMock(),
        set_command_log=Mock(),
    )
    event = wavelink.TrackEnd.__new__(wavelink.TrackEnd)
    event.node, event.reason, event.track = node, reason, {"encoded": live.id}

    await event_steps._he_track_end(player, event)

    player.process_next.assert_not_awaited()
    player.track_end.assert_not_awaited()


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_vote_message_sent_while_the_player_is_destroyed_is_closed(world):
    world.members.clear()
    world.channel.members.clear()
    for i in range(3):
        world.add(member(10 + i, world.channel))
    player = world.player(creator=99)
    await world.radio.request_live(world.inter(world.members[10]), UUID)
    sent = player._sent

    async def destroyed_while_sending(*args, **kwargs):
        player.is_closing = True
        await world.radio.forget(player)  # a call esvaziou durante o envio
        for _ in range(3):
            await asyncio.sleep(0)  # o Discord ainda não respondeu: o fechamento roda sem a mensagem
        return await sent(*args, **kwargs)

    player.text_channel.send.side_effect = destroyed_while_sending
    with pytest.raises(Refused):
        await world.radio.leave_for_music(world.members[10], player)
    for _ in range(3):
        await asyncio.sleep(0)  # a mensagem fecha numa tarefa própria

    assert player.radio_vote is None
    assert player.messages[0].edit.await_args.kwargs["components"] == []


@pytest.mark.regression
@pytest.mark.asyncio
async def test_closing_the_jukebox_cancels_its_pending_tasks(world):
    pending = world.radio._spawn(asyncio.Event().wait())
    await world.radio.close()
    assert pending.cancelled() and not world.radio._tasks


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_station_start_cancelled_while_leaving_the_radio_never_leaves_the_live_playing(world):
    player = world.player(creator=99)
    await world.radio.request_live(world.inter(world.members[10]), UUID)
    assert player.current is not None and player.radio_mode is not None
    world.relay.revoke = AsyncMock(side_effect=asyncio.CancelledError)

    with pytest.raises(asyncio.CancelledError):
        await world.radio._start_station(player, NS(id="s"), NS(), name="S", starter_id=10)

    assert player.radio_mode is None and player.station is None and player.current is None


@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize("initial", [False, True])
async def test_radio_resume_preserves_a_concurrent_autoplay_toggle(initial):
    from empiremuse.cogs.player_resume import PlayerSession

    player = NS(autoplay=initial, keep_connected=True, node=NS(version=4), invoke_np=AsyncMock())

    async def toggle(**kwargs):
        player.autoplay = not player.autoplay

    await PlayerSession._start_resumed(NS(update_player=toggle), player, NS(), False, 0, True, radio_session=True)
    assert player.autoplay is not initial
