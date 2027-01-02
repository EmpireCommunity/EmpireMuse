"""O comando do dono que bloqueia uma música e a resposta de quem pede uma bloqueada (Alto). O dono vê o título e confirma: um link errado não
bloqueia nada. A recusa a quem não é dono está na matriz de ``test_owner_gate.py``."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import disnake
import pytest

from empiremuse.cogs.track_blocklist import TrackBlocklistCog
from empiremuse.i18n.service import get_i18n
from empiremuse.music_cog.tracks import TracksMixin
from empiremuse.rules.owner_gate import OwnerGateMode
from empiremuse.utils.db import LocalDatabase
from empiremuse.utils.music.errors import GenericError, PoolException
from empiremuse.utils.music.models import LavalinkPlaylist, LavalinkTrack
from empiremuse.utils.track_blocklist import Skipped, TrackBlocklist

pytestmark = [pytest.mark.critical, pytest.mark.asyncio]

OWNER, OTHER = 1, 2
VIDEO = "dQw4w9WgXcQ"
LINK = f"https://www.youtube.com/watch?v={VIDEO}"


def video(uid=VIDEO, **info):
    fields = dict(title="Título `x` @everyone", author="Artista", length=1, isStream=False, artworkUrl="")
    fields |= {"sourceName": "youtube", "identifier": uid, "uri": f"https://www.youtube.com/watch?v={uid}", **info}
    return LavalinkTrack(id_=f"enc:{uid}", info=fields, requester=1)


def playlist(*tracks):
    found = LavalinkPlaylist({"playlistInfo": {"name": "L"}, "tracks": []}, url="https://x.example")
    found.tracks = list(tracks)
    return found


class Desk:
    def __init__(self, folder, found=None):
        self.pool = NS(database=LocalDatabase(str(folder)), i18n=get_i18n(), get_all_bots=lambda: [])
        self.blocklist = self.pool.track_blocklist = TrackBlocklist(self.pool, clock=lambda: 1_800_000_000.0)
        self.blocklist.loaded = True
        self.music = TracksMixin()
        self.music.find_tracks = AsyncMock(return_value=(found if found is not None else [video()], "nó"))
        self.bot = NS(pool=self.pool, get_cog=lambda name: self.music, owner=NS(id=OWNER), env_owner_ids={OWNER})
        self.bot.owner_gate = OwnerGateMode.ENV
        self.music.bot, self.pool.servers = self.bot, NS(main_bot=lambda: self.bot)
        self.asked = NS(edit=AsyncMock())
        self.ctx = NS(guild=None, author=NS(id=OWNER), send=AsyncMock(return_value=self.asked))
        self.cog = TrackBlocklistCog(self.bot)

    async def run(self, *args):
        await self.cog.block.callback(self.cog, self.ctx, *args)
        return self.ctx.send.await_args.args[0]

    @property
    def view(self):
        return self.ctx.send.await_args.kwargs["view"]

    async def press(self, button, who=OWNER):
        response = NS(defer=AsyncMock(), edit_message=AsyncMock(), send_message=AsyncMock())
        inter = NS(author=NS(id=who), response=response, edit_original_message=AsyncMock())
        inter.delete_original_response = inter.delete_original_message = AsyncMock()
        if await self.view.interaction_check(inter):
            await self.view.children[button].callback(inter)
        return inter

    @property
    def keys(self):
        return [record.key for record in self.blocklist.listed()]


@pytest.fixture
def desk(tmp_path):
    return lambda **kwargs: Desk(tmp_path, **kwargs)


CONFIRM, CANCEL = 0, 1


async def test_the_owner_sees_the_title_and_only_the_confirmation_blocks(desk):
    here = desk()

    question = await here.run("adicionar", f"<{LINK}&list=PLabc>", "illegal")

    assert here.music.find_tracks.await_args.args[0] == LINK  # sem a playlist por onde foi aberta
    assert "Título" in question and f"youtube:{VIDEO}" in question and here.keys == []
    assert here.ctx.send.await_args.kwargs["allowed_mentions"].everyone is False
    inter = await here.press(CONFIRM)
    assert here.keys == [f"youtube:{VIDEO}"] and here.blocklist.listed()[0].reason == "illegal"
    assert "bloqueada" in inter.edit_original_message.await_args.kwargs["content"]


@pytest.mark.parametrize("way", ["cancel", "another person", "no longer owner", "timeout"])
async def test_without_the_owners_confirmation_nothing_is_blocked(desk, way):
    here = desk()
    await here.run("adicionar", LINK)

    if way == "cancel":
        await here.press(CANCEL)
    elif way == "another person":
        assert (await here.press(CONFIRM, OTHER)).response.send_message.await_args.kwargs["ephemeral"]
    elif way == "no longer owner":
        here.bot.env_owner_ids = {OTHER}
        await here.press(CONFIRM)
    else:
        await here.view.on_timeout()
        assert here.asked.edit.await_args.kwargs["view"] is None

    assert here.keys == []


@pytest.mark.parametrize(
    ("args", "found"),
    [
        (("adicionar", "nome da música"), None),
        (("adicionar", ""), None),
        (("adicionar", LINK, "porque sim"), None),
        (("adicionar", LINK), playlist(video())),
        (("adicionar", LINK), [video(), video("aaaaaaaaaaa")]),
        (("adicionar", "https://x.example/a"), [video("", uri="https://x.example/a")]),
        # o endereço de um arquivo solto pode trazer uma assinatura, e outro parâmetro o tocaria de novo
        (
            ("adicionar", "https://x.example/a.mp3?token=s"),
            [video("https://x.example/a.mp3?token=s", sourceName="http", uri="https://x.example/a.mp3?token=s")],
        ),
        (("remover", "nome da música"), None),
    ],
)
async def test_what_is_not_one_song_is_refused_before_the_question(desk, args, found):
    here = desk(found=found)

    with pytest.raises(GenericError):
        await here.run(*args)

    here.ctx.send.assert_not_awaited()


@pytest.mark.regression
@pytest.mark.parametrize(("source", "stored"), [("soundcloud", ""), ("youtube", ""), ("deezer", "GBARL9300135")])
async def test_an_isrc_only_counts_from_a_site_that_checks_it(desk, source, stored):
    """No SoundCloud quem envia a faixa escreve o ISRC: um falso bloquearia o sucesso de outra pessoa em todo lugar."""
    uri = "https://soundcloud.com/a/b" if source == "soundcloud" else LINK
    here = desk(found=[video(sourceName=source, uri=uri, isrc="GBARL9300135")])

    question = await here.run("adicionar", LINK)
    await here.press(CONFIRM)

    assert here.blocklist.listed()[0].isrc == stored and ("GBARL9300135" in question) is bool(stored)


async def test_a_song_leaves_the_list_by_its_id_or_link_without_opening_the_link(desk):
    here = desk()
    await here.blocklist.add(f"youtube:{VIDEO}", "", "copyright")
    await here.blocklist.add("soundcloud:123", "", "other")

    assert f"youtube:{VIDEO}" in await here.run("lista") and "soundcloud:123" in await here.run("lista")
    assert "desbloqueada" in await here.run("remover", "soundcloud:123")
    assert "desbloqueada" in await here.run("remover", LINK)
    assert "não estava" in await here.run("remover", LINK)
    assert here.keys == [] and not here.music.find_tracks.await_count


async def test_removing_says_when_another_record_still_refuses_the_song(desk):
    here = desk()
    await here.blocklist.add("spotify:x", "GBARL9300135", "copyright")
    await here.blocklist.add("deezer:1", "GBARL9300135", "copyright")
    await here.blocklist.add("deezer:2", "", "copyright")

    assert "`spotify:x`" in await here.run("remover", "deezer:1")
    assert "continua" not in await here.run("remover", "spotify:x")
    assert "continua" not in await here.run("remover", "deezer:2")


@pytest.mark.parametrize(("missed", "source", "lines"), [(0, "deezer", 1), (2, "deezer", 2), (0, "youtube", 2)])
async def test_the_answer_says_what_is_left_to_do(desk, missed, source, lines):
    """Quem não respondeu pode ainda tocar a música; e, sem ISRC, a do Spotify precisa do próprio bloqueio."""
    here = desk(found=[video(sourceName=source, isrc="GBARL9300135")])
    here.blocklist.skip_playing = AsyncMock(return_value=Skipped(3, missed))
    await here.run("adicionar", LINK)

    answer = (await here.press(CONFIRM)).edit_original_message.await_args.kwargs["content"].splitlines()

    assert len(answer) == lines and "3" in answer[0]
    assert ("Spotify" in answer[-1]) is (source == "youtube") and (not missed or "2" in answer[1])


async def test_the_database_down_is_never_told_as_done(desk):
    here = desk()
    await here.blocklist.add("soundcloud:123", "", "other")
    here.pool.database = NS(update_data=AsyncMock(side_effect=OSError), delete_many=AsyncMock(side_effect=OSError))
    here.blocklist.loaded = False

    await here.run("adicionar", LINK)
    inter = await here.press(CONFIRM)

    assert "não respondeu" in inter.edit_original_message.await_args.kwargs["content"]
    assert "não respondeu" in await here.run("remover", "soundcloud:123")
    assert here.keys == ["soundcloud:123"] and "ainda não foi lida" in await here.run("lista")


async def test_a_question_already_deleted_does_not_break_the_timeout(desk):
    here = desk()
    await here.run("adicionar", LINK)
    here.asked.edit.side_effect = disnake.HTTPException(NS(status=404, reason=""), "")

    await here.view.on_timeout()


async def test_only_the_main_bot_answers(desk):
    here = desk()
    assert await here.cog.cog_check(here.ctx)
    here.pool.servers = NS(main_bot=lambda: None)

    with pytest.raises(PoolException):
        await here.cog.cog_check(here.ctx)


# ---------------------------------------------------------------------- quem pede


async def ask(here):
    return (await here.music.get_tracks("x", here.ctx, here.ctx.author))[0]


async def test_who_asks_for_a_blocked_song_gets_an_answer_without_the_reason(desk):
    here = desk()
    await here.blocklist.add(f"youtube:{VIDEO}", "", "copyright")

    with pytest.raises(GenericError) as refused:
        await ask(here)

    assert str(refused.value.text) == "Esta música não está disponível no EmpireMuse."


async def test_the_rest_of_a_search_or_playlist_still_comes(desk):
    other = video("aaaaaaaaaaa")
    for found in ([video(), other], playlist(video(), other)):
        here = desk(found=found)
        await here.blocklist.add(f"youtube:{VIDEO}", "", "copyright")
        answer = await ask(here)
        assert type(answer) is type(found) and list(getattr(answer, "tracks", answer)) == [other]
