"""``/voteskip`` e a recontagem quando alguém sai, entra ou ensurdece: o comando e o ``track_end`` de verdade, com call e player falsos."""

import asyncio
from collections import deque
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import disnake
import pytest

from empiremuse.cogs.music import Music
from empiremuse.i18n.service import get_i18n
from empiremuse.rules.skip_vote import SongVotes
from empiremuse.utils.music.errors import GenericError
from empiremuse.utils.music.models.player_events import PlayerEventsMixin


def song(uid="a", **extra):
    info = {"extra": {"track_loops": extra.pop("loops", 0)}}
    track = NS(unique_id=uid, info=info, is_stream=False, duration=200_000, autoplay=False, **extra)
    track.track_loops = info["extra"]["track_loops"]
    return track


class Player(PlayerEventsMixin):
    def __init__(self, guild, current, queue=(), loop=False):
        self.guild, self.current, self.last_track, self.queue = guild, current, current, deque(queue)
        self.votes, self.loop, self.locked, self.is_closing = SongVotes(), loop, False, False
        self.is_previows_music, self.played, self.ignore_np_once = False, deque(), False
        self.tr, self.logs, self.nexts = get_i18n().for_locale("pt-BR"), [], 0

    def set_command_log(self, text="", emoji="", controller=False):
        self.logs.append(text)

    async def process_next(self, inter=None):
        self.nexts += 1
        self.current = self.last_track = self.queue.popleft() if self.queue else None


class Call:
    """A call com ``people`` pessoas (ids 1, 2, …), o bot que toca e o cog."""

    def __init__(self, monkeypatch, people, **player):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        self.channel = NS(id=50, members=[])
        self.guild = NS(id=1, me=NS(voice=NS(channel=self.channel)), preferred_locale=None)
        self.people = {i: self._member(i) for i in range(1, people + 1)}
        self.channel.members = list(self.people.values())
        self.player = Player(self.guild, **({"current": song("a"), "queue": [song("b"), song("c")]} | player))
        self.bot = NS(
            user=NS(id=900),
            music=NS(players={1: self.player}),
            config={"VOTE_SKIP_AMOUNT": 3},
            pool=NS(i18n=get_i18n()),
            get_color=lambda *_: 0,
        )
        self.cog = Music.__new__(Music)
        self.cog.bot, self.said = self.bot, []
        monkeypatch.setattr(Music, "interaction_message", self._say)

    def _member(self, uid, deaf=False):
        voice = NS(channel=self.channel, self_deaf=deaf, deaf=False)
        return NS(id=uid, bot=False, voice=voice, mention=f"<@{uid}>", guild=self.guild)

    async def _say(self, inter, txt, emoji="", **_):
        self.said.append(txt[1])

    async def vote(self, uid):
        inter = NS(author=self.people[uid], guild_id=1, guild=self.guild, bot=self.bot)
        await Music.voteskip.callback(self.cog, inter)

    async def change(self, uid, *, deaf=None, leave=False):
        member = self.people[uid]
        before = NS(**vars(member.voice))
        if leave:
            self.channel.members.remove(member)
            member.voice = NS(channel=None, self_deaf=False, deaf=False)
        else:
            if member not in self.channel.members:
                self.channel.members.append(member)  # voltou para a call
            member.voice = NS(channel=self.channel, self_deaf=deaf, deaf=False)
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
    call = Call(monkeypatch, people=2)

    async def late_vote(_, inter, txt, emoji="", **__):
        with pytest.raises(GenericError, match="passou"):
            await call.vote(2)

    monkeypatch.setattr(Music, "interaction_message", late_vote)
    await call.vote(1)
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

    monkeypatch.setattr(Music, "interaction_message", answer)
    if failure is None:
        await call.vote(1)
    else:
        with pytest.raises(disnake.DiscordException):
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

    monkeypatch.setattr(Music, "interaction_message", fails)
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

    monkeypatch.setattr(Music, "interaction_message", ending)
    await call.vote(1)
    assert (call.player.loop, current.info["extra"]["track_loops"], call.player.nexts) == (False, 0, 0)


@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_song_that_ends_while_its_vote_is_answered_does_not_start_again(monkeypatch):
    call = Call(monkeypatch, people=1, loop="current")

    async def ends(*_, **__):
        await call.player.track_end()  # o fim natural, com a repetição ligada quando o voto chegou
        await call.player.process_next()

    monkeypatch.setattr(Music, "interaction_message", ends)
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

    monkeypatch.setattr(Music, "interaction_message", recovers)
    await call.vote(2)
    assert call.player.nexts == 0 and len(call.player.votes.ballots) == 1
    monkeypatch.setattr(Music, "interaction_message", call._say)
    await call.vote(3)
    assert call.player.nexts == 1 and call.player.current.unique_id == "b"


@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_answers_use_the_language_already_loaded(monkeypatch):
    call = Call(monkeypatch, people=4)
    call.bot.pool = NS(i18n=NS(for_guild=AsyncMock(side_effect=AssertionError("esperou o idioma no banco"))))
    await call.vote(1)
    with pytest.raises(GenericError, match="já votou"):
        await call.vote(1)
    call.guild.me.voice = None
    with pytest.raises(GenericError, match="reconectando"):
        await call.vote(2)
    assert "1 de 2" in call.said[-1]
