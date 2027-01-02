"""``/voteskip`` e a recontagem quando alguém sai, entra ou ensurdece: o comando e o ``track_end`` de verdade, com call e player falsos."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import disnake
import pytest

from empiremuse.cogs.music import Music
from empiremuse.rules.skip_vote import SongVotes
from empiremuse.utils.music.errors import GenericError
from empiremuse.utils.music.models.player_events import PlayerEventsMixin
from tests.support.player_world import Player as WorldPlayer
from tests.support.player_world import World


def song(uid="a", **extra):
    info = {"extra": {"track_loops": extra.pop("loops", 0)}}
    track = NS(unique_id=uid, info=info, is_stream=False, duration=200_000, autoplay=False, requester=1, **extra)
    track.track_loops = info["extra"]["track_loops"]
    return track


class Player(PlayerEventsMixin, WorldPlayer):
    """O player da call falsa com o ``track_end`` de verdade (repetição, voltas e histórico)."""

    nexts = 0

    async def process_next(self, inter=None, force_np=False, start_paused=False):
        self.nexts += 1
        self.current = self.last_track = self.queue.popleft() if self.queue else None


class Call:
    """A call com ``people`` pessoas (ids 1, 2, …), o bot que toca, o serviço e o cog."""

    def __init__(self, monkeypatch, people, current=None, queue=None, loop=False):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        queue = [song("b"), song("c")] if queue is None else queue
        self.world = World(people, current=None, queue=queue, player=Player, loop=loop)
        self.player, self.channel, self.guild = self.world.player, self.world.channel, self.world.guild
        self.player.current = self.player.last_track = current or song("a")
        self.people, self.bot = self.world.people, self.world.bot
        self.cog = self.world.cog(Music)
        self.said, self.say = self.cog.said, self.cog.interaction_message

    def answer(self, reply):
        """O que acontece enquanto o bot responde ao voto."""
        self.cog.interaction_message = reply

    async def vote(self, uid):
        await Music.voteskip.callback(self.cog, self.world.inter(uid))

    async def change(self, uid, *, deaf=None, leave=False):
        member = self.people[uid]
        before = NS(**vars(member.voice))
        if leave:
            self.world.leave(uid)
            member.voice = NS(channel=None, self_deaf=False, deaf=False)
        else:
            self.world.join(uid, deaf=bool(deaf))  # voltou para a call ou mudou o áudio
        await self.cog.skip_vote_recount(member, before, member.voice)


@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_vote_that_completes_half_of_the_call_skips(monkeypatch):
    """Com 3 votos configurados o comando pedia um 4º; agora conta a call, não a opção."""
    call = Call(monkeypatch, people=6)
    await call.vote(1)
    await call.vote(2)
    assert call.player.nexts == 0
    await call.vote(3)
    assert call.player.nexts == 1 and call.player.current.unique_id == "b"
    assert call.said[-1].startswith("<@3>") and "3 de 3" in call.said[-1]
    assert call.player.votes == SongVotes()


@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_passed_vote_leaves_the_loop_instead_of_replaying_the_song(monkeypatch):
    current = song("a", loops=3)
    call = Call(monkeypatch, people=1, current=current, loop="current")
    await call.vote(1)
    assert call.player.current.unique_id == "b" and call.player.loop is False
    assert current.info["extra"]["track_loops"] == 0 and current not in call.player.queue


@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_vote_of_who_left_no_longer_counts(monkeypatch):
    call = Call(monkeypatch, people=5)
    await call.vote(1)
    await call.change(1, leave=True)
    await call.vote(2)
    assert call.player.nexts == 0 and "1 de 2" in call.said[-1]


@pytest.mark.critical
@pytest.mark.asyncio
@pytest.mark.parametrize("how", [{"leave": True}, {"deaf": True}])
async def test_when_fewer_people_can_vote_the_votes_already_cast_may_pass(monkeypatch, how):
    call = Call(monkeypatch, people=3)
    await call.vote(1)
    assert call.player.nexts == 0
    await call.change(3, **how)
    assert call.player.nexts == 1 and call.player.current.unique_id == "b"


@pytest.mark.critical
@pytest.mark.asyncio
async def test_deafening_drops_the_vote_and_it_does_not_return(monkeypatch):
    call = Call(monkeypatch, people=4)
    await call.vote(1)
    await call.change(1, deaf=True)
    await call.change(1, deaf=False)
    await call.vote(2)
    assert call.player.nexts == 0 and "1 de 2" in call.said[-1]


@pytest.mark.critical
@pytest.mark.asyncio
async def test_refused_votes_say_why_and_change_nothing(monkeypatch):
    call = Call(monkeypatch, people=5)
    await call.vote(1)
    with pytest.raises(GenericError, match="já votou"):
        await call.vote(1)
    await call.change(2, deaf=True)
    with pytest.raises(GenericError, match="áudio ligado"):
        await call.vote(2)
    assert call.player.nexts == 0 and len(call.player.votes.ballots) == 1


@pytest.mark.critical
@pytest.mark.asyncio
async def test_a_vote_during_the_answer_of_the_winning_one_does_not_skip_the_next_song(monkeypatch):
    give_way = asyncio.sleep  # o Call troca o sleep; este deixa o outro voto começar
    call = Call(monkeypatch, people=2)
    late = []

    async def late_vote(inter, txt, emoji="", **__):  # o voto da pessoa 2 chega enquanto o bot responde ao que passou
        late.append(asyncio.ensure_future(call.vote(2)))
        await give_way(0)

    call.answer(late_vote)
    await call.vote(1)
    with pytest.raises(GenericError, match="A música mudou"):
        await late[0]
    assert call.player.nexts == 1 and call.player.current.unique_id == "b"


@pytest.mark.critical
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, disnake.DiscordException()])
async def test_the_song_that_passed_is_the_one_skipped_even_if_the_answer_fails_or_the_song_changed(
    monkeypatch, failure
):
    call = Call(monkeypatch, people=1)

    async def answer(*_, **__):
        if failure is not None:
            raise failure
        call.player.current = song("outra")  # a música terminou sozinha enquanto o bot respondia

    call.answer(answer)
    with pytest.raises(GenericError if failure is None else disnake.DiscordException):
        await call.vote(1)
    assert call.player.nexts == (0 if failure is None else 1)


# ---------------------------------------------------------------------- o bot fora da call e o player se recuperando


@pytest.mark.regression
@pytest.mark.asyncio
async def test_with_the_bot_out_of_the_call_the_vote_is_refused_and_the_count_is_kept(monkeypatch):
    call = Call(monkeypatch, people=4)
    await call.vote(1)
    before = call.player.votes
    call.guild.me.voice = None
    with pytest.raises(GenericError, match="reconectando"):
        await call.vote(2)
    assert call.player.votes == before and call.player.nexts == 0


@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize("away", ["song", "bot"], ids=["o player se recupera", "o bot reconecta"])
async def test_who_leaves_and_returns_while_the_player_recovers_has_no_vote(monkeypatch, away):
    call = Call(monkeypatch, people=4)
    await call.vote(1)
    voted, voice = call.player.current, call.guild.me.voice
    if away == "song":
        call.player.current = None
    else:
        call.guild.me.voice = None
    await call.change(1, leave=True)
    await call.change(1, deaf=False)
    call.player.current, call.guild.me.voice = voted, voice
    await call.cog.skip_vote_on_start(call.player)
    await call.vote(2)
    assert call.player.nexts == 0 and "1 de 2" in call.said[-1]


@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize(("starts", "skips"), [("a", 1), ("outra", 0)], ids=["a votada", "outra"])
async def test_votes_that_became_enough_while_locked_skip_only_the_voted_song_and_only_once(monkeypatch, starts, skips):
    call = Call(monkeypatch, people=3)
    await call.vote(1)
    call.player.locked = True
    await call.change(3, leave=True)
    assert call.player.nexts == 0
    call.player.locked = False
    call.player.current = call.player.current if starts == "a" else song(starts)
    for _ in range(2):
        await call.cog.skip_vote_on_start(call.player)
    assert call.player.nexts == skips


@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_vote_that_passes_while_the_player_fails_is_applied_when_the_song_starts_again(monkeypatch):
    call = Call(monkeypatch, people=1)
    voted = call.player.current

    async def fails(*_, **__):
        call.player.current, call.player.locked = None, True

    call.answer(fails)
    await call.vote(1)
    assert call.player.nexts == 0
    call.player.current, call.player.locked = voted, False
    await call.cog.skip_vote_on_start(call.player)
    assert call.player.nexts == 1 and call.player.current.unique_id == "b"


@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_song_voted_out_in_its_last_second_does_not_repeat(monkeypatch):
    current = song("a", loops=2)
    call = Call(monkeypatch, people=1, current=current, loop="current")

    async def ending(*_, **__):
        call.player.locked = True

    call.answer(ending)
    await call.vote(1)
    assert (call.player.loop, current.info["extra"]["track_loops"], call.player.nexts) == (False, 0, 0)


@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_song_that_ends_while_its_vote_is_answered_does_not_start_again(monkeypatch):
    call = Call(monkeypatch, people=1, loop="current")

    async def ends(*_, **__):
        await call.player.track_end()  # o fim natural, com a repetição ligada quando o voto chegou
        await call.player.process_next()

    call.answer(ends)
    with pytest.raises(GenericError, match="A música mudou"):  # a resposta é corrigida: a votada acabou sozinha
        await call.vote(1)
    assert call.player.current.unique_id == "b" and call.player.nexts == 1
    assert [t.unique_id for t in call.player.queue] == ["c"]


@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_vote_that_lost_its_quorum_during_the_answer_does_not_skip(monkeypatch):
    call = Call(monkeypatch, people=4)
    await call.vote(1)

    async def recovers(*_, **__):  # durante a resposta: alguém que votou sai e volta, e a música recomeça
        await call.change(1, leave=True)
        await call.change(1, deaf=False)
        await call.cog.skip_vote_on_start(call.player)

    call.answer(recovers)
    await call.vote(2)
    assert call.player.nexts == 0 and {b.user_id for b in call.player.votes.ballots} == {2}
    call.answer(call.say)
    await call.vote(3)
    assert call.player.nexts == 1 and call.player.current.unique_id == "b"


@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_voter_who_left_during_the_answer_is_not_counted_before_the_call_event_arrives(monkeypatch):
    call = Call(monkeypatch, people=4)
    await call.vote(1)

    async def leaves(*_, **__):  # a pessoa já saiu da call, mas o evento de voz ainda não foi tratado
        call.channel.members.remove(call.people[1])

    call.answer(leaves)
    await call.vote(2)
    assert call.player.nexts == 0 and {b.user_id for b in call.player.votes.ballots} == {2}


@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_answers_use_the_language_already_loaded(monkeypatch):
    call = Call(monkeypatch, people=4)
    waits = NS(for_guild=AsyncMock(side_effect=AssertionError("esperou o idioma no banco")))
    call.cog.bot.pool = NS(i18n=waits, player_control=call.world.service)
    await call.vote(1)
    with pytest.raises(GenericError, match="já votou"):
        await call.vote(1)
    call.guild.me.voice = None
    with pytest.raises(GenericError, match="reconectando"):
        await call.vote(2)
    assert "1 de 2" in call.said[-1]
