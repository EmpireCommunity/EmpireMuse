"""Comandos do dono das capas (Alto, IC4): entrada validada antes de qualquer efeito, a origem (servidores) só no privado do dono, e
banco fora vira recusa clara (nunca "feito"). A recusa a quem não é dono está na matriz de ``test_owner_gate.py``."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import disnake
import pytest

from empiremuse.cogs.playlist_covers import PlaylistCovers
from empiremuse.rules.playlist_cover import plc_name
from empiremuse.utils.music.errors import GenericError
from empiremuse.utils.music.playlist_cover_store import ALLOWED, BLOCKED, RefRecord

pytestmark = pytest.mark.critical

COVER_HEX = "0123456789abcdef0123"
GID = 111


def make_cog():
    service = SimpleNamespace(
        enabled=True,
        guilds={GID: ALLOWED},
        block_key=AsyncMock(return_value=(2, 1)),
        unblock_key=AsyncMock(return_value=True),
        set_guild=AsyncMock(),
        origin=AsyncMock(return_value=RefRecord(frozenset({GID, 222}), GID, 1_800_000_000.0, 1_800_000_000.0)),
    )
    guild = SimpleNamespace(name="Servidor **A**")
    bot = SimpleNamespace(pool=SimpleNamespace(playlist_covers=service, get_all_bots=lambda: [bot]))
    bot.get_guild = lambda gid: guild if gid == GID else None
    ctx = SimpleNamespace(reply=AsyncMock(), author=SimpleNamespace(send=AsyncMock()))
    return PlaylistCovers(bot), service, ctx


async def run(cog, ctx, *args, extra=""):
    await cog.capas.callback(cog, ctx, *args, extra=extra)


@pytest.mark.asyncio
async def test_block_takes_plc_name_or_key_and_reports_the_apps_that_failed():
    cog, service, ctx = make_cog()

    await run(cog, ctx, "bloquear", plc_name(COVER_HEX), extra="nsfw")

    service.block_key.assert_awaited_once_with(COVER_HEX, "nsfw")
    assert "2 emoji(s) apagado(s)" in ctx.reply.await_args.args[0] and "1 app(s)" in ctx.reply.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        ("bloquear", "plc_xyz"),
        ("bloquear", "../" + COVER_HEX),
        ("desbloquear", ""),
        ("origem", "<:plc_x:1>"),
        ("servidor", "apagar"),
        ("servidor", "liberar"),
    ],
)
async def test_bad_input_is_refused_before_any_effect(args):
    cog, service, ctx = make_cog()

    with pytest.raises(GenericError):
        await run(cog, ctx, *args, extra="12a" if args[0] == "servidor" else "")

    service.block_key.assert_not_awaited()
    service.set_guild.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unknown_reason_is_refused():
    cog, service, ctx = make_cog()

    with pytest.raises(GenericError):
        await run(cog, ctx, "bloquear", COVER_HEX, extra="porque sim")

    service.block_key.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("verb", "status"), [("liberar", ALLOWED), ("bloquear", BLOCKED), ("remover", None)])
async def test_the_owner_list_commands_set_the_server_status(verb, status):
    cog, service, ctx = make_cog()

    await run(cog, ctx, "servidor", verb, extra=str(GID))

    service.set_guild.assert_awaited_once_with(GID, status)


@pytest.mark.asyncio
async def test_the_origin_goes_only_to_the_owner_dm_with_names_escaped():
    cog, _service, ctx = make_cog()

    await run(cog, ctx, "origem", COVER_HEX)

    dm = ctx.author.send.await_args.args[0]
    assert f"`{GID}`" in dm and "`222`" in dm and "\\*\\*A\\*\\*" in dm
    assert str(GID) not in ctx.reply.await_args.args[0]


@pytest.mark.asyncio
async def test_a_closed_dm_never_falls_back_to_the_channel():
    cog, _service, ctx = make_cog()
    ctx.author.send.side_effect = disnake.HTTPException(SimpleNamespace(status=403, reason="x"), "fechado")

    with pytest.raises(GenericError):
        await run(cog, ctx, "origem", COVER_HEX)

    ctx.reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_database_failure_is_a_clear_refusal_never_done():
    cog, service, ctx = make_cog()
    service.unblock_key.side_effect = TimeoutError("banco")

    with pytest.raises(GenericError) as raised:
        await run(cog, ctx, "desbloquear", COVER_HEX)

    assert "nada mudou" in str(raised.value)
    ctx.reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_action_shows_the_usage_and_the_switch_state():
    cog, _service, ctx = make_cog()

    await run(cog, ctx)

    assert "Chave global: ligada. Servidores liberados: 1." in ctx.reply.await_args.args[0]
