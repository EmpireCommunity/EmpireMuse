"""O comando do dono que bloqueia uma música no bot inteiro (aviso de direitos autorais): ``bloqueio``, só prefixo e só dono.

O dono manda o link, vê o título e confirma: um link errado não bloqueia outra música. A lista e a conferência são de ``pool.track_blocklist``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import disnake
from disnake.ext import commands

from empiremuse.rules.i18n import fit
from empiremuse.rules.node_links import SPOTIFY
from empiremuse.rules.player_links import read_track_link
from empiremuse.rules.track_block import COPYRIGHT, REASONS, link_key, main_key, trusted_isrc
from empiremuse.utils.confirm_view import ConfirmView
from empiremuse.utils.music.converters import md_code
from empiremuse.utils.music.errors import GenericError, PoolException
from empiremuse.utils.owner_gate import admin_owner_only, is_admin_owner
from empiremuse.utils.track_blocklist import BlocklistUnavailable, TrackBlocklist

if TYPE_CHECKING:
    from empiremuse.utils.client import BotCore, CustomContext

logger = logging.getLogger(__name__)

ADD, REMOVE = frozenset({"adicionar", "add"}), frozenset({"remover", "remove"})
LISTED_MAX = 20
MESSAGE_MAX = 2000
NO_MENTIONS = disnake.AllowedMentions.none()


class ConfirmBlock(ConfirmView):
    message: Any = None

    async def on_timeout(self) -> None:
        """A pergunta é uma mensagem comum: sem resposta, perde os botões e diz que nada mudou."""
        if self.message is None:
            return
        try:
            await self.message.edit(content=self.tr("track_block.expired"), view=None)
        except disnake.HTTPException as error:
            logger.warning("Músicas bloqueadas: pergunta não fechada (%s)", type(error).__name__)


class TrackBlocklistCog(commands.Cog, name="TrackBlocklist"):
    def __init__(self, bot: BotCore) -> None:
        self.bot = bot

    @property
    def blocklist(self) -> TrackBlocklist:
        assert self.bot.pool.track_blocklist is not None  # criada com o pool, antes de qualquer bot
        return self.bot.pool.track_blocklist

    async def cog_check(self, ctx: CustomContext) -> bool:
        """Todo bot carrega este cog: só o principal responde, como no ``maistocadas``."""
        if self.bot.pool.servers.main_bot() is not self.bot:
            raise PoolException("bloqueio: só o bot principal responde")
        return True

    @admin_owner_only()
    @commands.command(
        name="bloqueio",
        aliases=["blocklist"],
        hidden=True,
        description="Bloqueia uma música no bot inteiro (só dono).",
    )
    async def block(self, ctx: CustomContext, action: str = "", target: str = "", reason: str = COPYRIGHT) -> None:
        tr = await self.bot.pool.i18n.for_guild(ctx.guild)
        action, target = action.casefold(), target.strip("<>")
        if action in ADD:
            await self._ask(ctx, tr, target, reason.casefold())
            return
        text = await self._remove(ctx, tr, target) if action in REMOVE else self._listed(tr)
        await ctx.send(fit(text, MESSAGE_MAX), allowed_mentions=NO_MENTIONS)

    async def _find(self, ctx: CustomContext, tr: Any, target: str) -> tuple[Any, str]:
        """A faixa do link e a chave dela. Recusa o que não é um link de uma faixa só."""
        link = read_track_link(target)  # sem a playlist por onde a faixa foi aberta
        url = link.url if link is not None else target
        if not url.startswith(("https://", "http://")):
            raise GenericError(tr("track_block.bad_target"))
        music = self.bot.get_cog("Music")
        found, _ = await music.find_tracks(url, ctx, ctx.author, source=False)
        if hasattr(found, "tracks") or len(found) != 1:
            raise GenericError(tr("track_block.bad_target"))
        if (key := main_key(found[0].info)) is None:
            raise GenericError(tr("track_block.bad_target"))
        return found[0], key

    async def _ask(self, ctx: CustomContext, tr: Any, target: str, reason: str) -> None:
        if reason not in REASONS:
            raise GenericError(tr("track_block.bad_reason", reasons=", ".join(REASONS)))
        track, key = await self._find(ctx, tr, target)
        isrc = trusted_isrc(track.info)

        async def run(inter: disnake.MessageInteraction) -> None:
            await inter.response.defer()
            await inter.edit_original_message(
                content=await self._add(inter, tr, key, isrc, reason), view=None, allowed_mentions=NO_MENTIONS
            )

        view = ConfirmBlock(
            tr,
            ctx.author.id,
            run,
            confirm_key="track_block.confirm",
            cancel_key="track_block.cancel",
            cancelled_key="track_block.cancelled",
            not_yours_key="track_block.not_yours",
        )
        text = tr(
            "track_block.ask",
            title=md_code(track.title, limit=100),
            author=md_code(track.author, limit=100),
            key=key,
            isrc=isrc or "-",
            reason=reason,
        )
        view.message = await ctx.send(fit(text, MESSAGE_MAX), view=view, allowed_mentions=NO_MENTIONS)

    async def _add(self, inter: disnake.MessageInteraction, tr: Any, key: str, isrc: str, reason: str) -> str:
        if not is_admin_owner(self.bot, inter.author):  # o dono pode ter mudado entre a pergunta e o clique
            return tr("track_block.cancelled")
        try:
            await self.blocklist.add(key, isrc, reason)
        except BlocklistUnavailable:
            return tr("track_block.failed")
        skipped = await self.blocklist.skip_playing()
        lines = [tr("track_block.added", key=key, count=skipped.done)]
        if skipped.missed:
            lines.append(tr("track_block.missed", count=skipped.missed))
        if not isrc and not key.startswith(f"{SPOTIFY}:"):
            lines.append(tr("track_block.spotify_too"))
        return "\n".join(lines)

    async def _remove(self, ctx: CustomContext, tr: Any, target: str) -> str:
        """Pela chave da lista ou pelo link. O link que já diz o id não é aberto: a música pode nem existir mais no site."""
        known = {record.key: record for record in self.blocklist.listed()}
        key = target if target in known else link_key(target) or (await self._find(ctx, tr, target))[1]
        try:
            removed = await self.blocklist.remove(key)
        except BlocklistUnavailable:
            return tr("track_block.failed")
        text = tr("track_block.removed" if removed else "track_block.not_listed", key=key)
        isrc = known[key].isrc if key in known else ""
        others = [f"`{record.key}`" for record in self.blocklist.listed() if isrc and record.isrc == isrc]
        return "\n".join([text, tr("track_block.still_blocked", keys=", ".join(others))]) if others else text

    def _listed(self, tr: Any) -> str:
        records = self.blocklist.listed()
        lines = [f"- `{r.key}` · {r.reason} · <t:{r.at // 1000}:d>" for r in records[:LISTED_MAX]]
        if not self.blocklist.loaded:
            lines.insert(0, tr("track_block.not_loaded"))
        return "\n".join([tr("track_block.help", reasons=", ".join(REASONS), count=len(records)), *lines])


def setup(bot: BotCore) -> None:
    bot.add_cog(TrackBlocklistCog(bot))
