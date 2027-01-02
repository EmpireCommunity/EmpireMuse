# -*- coding: utf-8 -*-
"""Ícone da playlist pela capa (PI-60): liga o serviço do processo e os comandos do dono (IC4).

O serviço (``pool.playlist_covers``) é um por processo; cada bot do pool registra o app dele no READY. O comando ``capas`` é só do
dono do bot (``admin_owner_only``, o portão de ``OWNER_IDS``): bloquear e desbloquear uma capa, liberar, bloquear ou tirar um servidor
da lista e mostrar a origem de uma capa. A origem (servidores que a usam) vai só para o privado do dono, nunca para o canal nem o log.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

import disnake
from disnake.ext import commands

from empiremuse.rules.playlist_cover import parse_block_target, plc_name
from empiremuse.rules.usage import escape_markdown
from empiremuse.utils.music.app_emojis import error_kind
from empiremuse.utils.music.errors import GenericError
from empiremuse.utils.music.playlist_cover_service import PlaylistCoverService
from empiremuse.utils.music.playlist_cover_store import ALLOWED, BLOCK_REASONS, BLOCKED
from empiremuse.utils.others import CustomContext, pool_command
from empiremuse.utils.owner_gate import admin_owner_only

if TYPE_CHECKING:
    from empiremuse.utils.client import BotCore

logger = logging.getLogger(__name__)

USAGE = (
    "**Capas das playlists (emoji plc_)**\n"
    "`capas bloquear <plc_… ou chave> [motivo]` · `capas desbloquear <plc_… ou chave>`\n"
    "`capas origem <plc_… ou chave>` (resposta no seu privado)\n"
    "`capas servidor liberar|bloquear|remover <id do servidor>`\n"
    f"Motivos: {', '.join(sorted(BLOCK_REASONS))}."
)
GUILD_ACTIONS = {"liberar": ALLOWED, "bloquear": BLOCKED, "remover": None}
MAX_ORIGIN_LINES = 40


def service_of(bot) -> PlaylistCoverService:
    pool = bot.pool
    service = getattr(pool, "playlist_covers", None)
    if service is None:
        service = PlaylistCoverService(pool)
        pool.playlist_covers = service
    return service


def _key(target: str) -> str:
    key = parse_block_target(target)
    if key is None:
        raise GenericError("**Informe o nome `plc_` + 20 hex ou só os 20 hex da capa.**")
    return key


def _guild_id(text: str) -> int:
    value = text.strip()
    if not (value.isascii() and value.isdigit()) or len(value) > 20:
        raise GenericError("**Informe o id numérico do servidor.**")
    return int(value)


class PlaylistCovers(commands.Cog):
    def __init__(self, bot: BotCore):
        self.bot = bot
        self.service = service_of(bot)

    @commands.Cog.listener("on_ready")
    async def on_ready(self):
        if not self.service.loaded:
            await self.service.load()
        self.service.start()
        await self.service.register_bot(self.bot)

    async def cog_load(self):
        if self.bot.is_ready():
            await self.on_ready()

    @admin_owner_only()
    @pool_command(name="capas", hidden=True, description="Capas das playlists como emoji (só o dono do bot).")
    async def capas(self, ctx: CustomContext, action: str = "", target: str = "", *, extra: str = ""):
        action = action.lower()
        if action == "bloquear":
            await self._block(ctx, _key(target), (extra.split() or ["other"])[0].lower())
        elif action == "desbloquear":
            removed = await self._db(self.service.unblock_key(_key(target)))
            await ctx.reply(
                "Capa desbloqueada." if removed else "Essa capa não estava bloqueada.", fail_if_not_exists=False
            )
        elif action == "origem":
            await self._origin(ctx, _key(target))
        elif action == "servidor":
            await self._guild(ctx, target.lower(), extra)
        else:
            state = "ligada" if self.service.enabled else "desligada (expurgo)"
            allowed = sum(1 for status in self.service.guilds.values() if status == ALLOWED)
            await ctx.reply(
                f"{USAGE}\nChave global: {state}. Servidores liberados: {allowed}.", fail_if_not_exists=False
            )

    async def _db(self, coro):
        try:
            return await coro
        except Exception as error:  # noqa: BLE001 - o dono precisa saber que não valeu
            logger.warning("Capas: comando do dono falhou (db, %s)", error_kind(error))
            raise GenericError("**O banco não respondeu; nada mudou. Tente de novo.**") from None

    async def _block(self, ctx: CustomContext, key: str, reason: str):
        if reason not in BLOCK_REASONS:
            raise GenericError(f"**Motivo inválido.** Use: {', '.join(sorted(BLOCK_REASONS))}.")
        deleted, failed = await self._db(self.service.block_key(key, reason))
        text = f"Capa `{plc_name(key)}` bloqueada: {deleted} emoji(s) apagado(s)."
        if failed:
            text += f" {failed} app(s) não responderam; o coletor apaga no próximo ciclo."
        await ctx.reply(text, fail_if_not_exists=False)

    async def _guild(self, ctx: CustomContext, verb: str, extra: str):
        if verb not in GUILD_ACTIONS:
            raise GenericError("**Use `capas servidor liberar|bloquear|remover <id>`.**")
        gid = _guild_id(extra)
        await self._db(self.service.set_guild(gid, GUILD_ACTIONS[verb]))
        await ctx.reply(f"Servidor `{gid}`: {verb} feito.", fail_if_not_exists=False)

    def _guild_label(self, gid: int) -> str:
        if not gid:
            return "(dados do servidor apagados)"
        guild: Optional[disnake.Guild] = next(
            (g for b in self.bot.pool.get_all_bots() if (g := b.get_guild(gid)) is not None), None
        )
        name = escape_markdown(guild.name[:80]) if guild is not None else "(nenhum bot do pool está nele)"
        return f"`{gid}` {name}"

    async def _origin(self, ctx: CustomContext, key: str):
        record = await self._db(self.service.origin(key))
        if record is None:
            raise GenericError("**Nenhum servidor registrado para essa capa.**")
        lines = [self._guild_label(gid) for gid in sorted(record.guilds)[:MAX_ORIGIN_LINES]]
        text = (
            f"Origem de `{plc_name(key)}`\nPrimeiro: {self._guild_label(record.first_guild)} em <t:{int(record.first_at)}:f>\n"
            f"Em uso ({len(record.guilds)}):\n" + ("\n".join(lines) or "nenhum")
        )
        try:
            await ctx.author.send(text[:1900], allowed_mentions=disnake.AllowedMentions.none())
        except disnake.HTTPException:
            raise GenericError("**Não consegui enviar no seu privado; abra as mensagens diretas e repita.**") from None
        await ctx.reply("Enviei a origem no seu privado.", fail_if_not_exists=False)


def setup(bot: BotCore):
    bot.add_cog(PlaylistCovers(bot))
