# -*- coding: utf-8 -*-

from typing import Optional

import disnake
from disnake.ext import commands

from empiremuse.utils.music.guild_text import guild_text
from empiremuse.utils.music.live_mark import is_live
from empiremuse.music_cog.radio_guard import confirm_leave_radio
from empiremuse.i18n import localized
from empiremuse.rules.skip_vote import Action, Listener, SongVotes, cast, drop, eligible_voters, recount, reopen, tally
from empiremuse.utils.music.checks import (
    check_voice,
    has_player,
    has_source,
    is_requester,
    is_dj,
    check_stage_topic,
    check_queue_loading,
    check_yt_cooldown,
)
from empiremuse.utils.music.converters import md_link
from empiremuse.utils.music.errors import (
    GenericError,
    NoSource,
)
from empiremuse.utils.music.models import (
    LavalinkPlayer,
    LavalinkTrack,
)
from empiremuse.utils.others import (
    CustomContext,
    queue_track_index,
    pool_command,
)
from empiremuse.utils.radio.jukebox_radio import voter_ok

# O corpo da classe usa estes nomes, então eles precisam existir neste módulo.
from empiremuse.music_cog.shared import (
    case_sensitive_args,
)


def call_listeners(player: LavalinkPlayer) -> Optional[list[Listener]]:
    """As pessoas na call, pelo cache do bot que toca; ``None`` se ele está fora de uma call (caiu e vai voltar)."""
    channel = getattr(getattr(player.guild.me, "voice", None), "channel", None)
    if channel is None:
        return None
    return [Listener(m.id, deafened=not voter_ok(m, player)) for m in channel.members if not m.bot]


def leave_repeat(player: LavalinkPlayer, track_id: str) -> bool:
    """A música votada não se repete mais (nem pela repetição do player, nem pelas voltas dela). ``False`` se ela já não é a atual."""
    track = player.current
    if track is None or track.unique_id != track_id or player.is_closing:
        return False
    if player.loop == "current":
        player.loop = False
    track.info["extra"]["track_loops"] = 0
    return True


async def skip_by_vote(player: LavalinkPlayer, track_id: str, approved: Optional[SongVotes] = None) -> None:
    """A votação passou: o efeito do ``/skip``, só se a música votada ainda é a atual.

    Com o player ocupado (a música está terminando ou vai recomeçar depois de uma falha) só a repetição sai agora; os votos ficam, e
    ``skip_vote_on_start`` refaz a conta se a mesma música começar de novo. ``approved`` é a votação que passou; se ela mudou desde então
    (alguém saiu, a música recomeçou), vale a contagem de agora."""
    changed = approved is not None and player.votes is not approved
    if player.votes.track_id == track_id:
        player.votes = reopen(player.votes)
    if changed:
        await recheck_votes(player)
        return
    if not leave_repeat(player, track_id) or player.locked:
        return

    player.votes = SongVotes()
    player.set_command_log(emoji="⏭️", text=player.tr("legacy.skip.vote_passed"))

    await player.track_end(ignore_track_loop=True)
    player.ignore_np_once = True
    await player.process_next()


async def recheck_votes(player: LavalinkPlayer) -> None:
    """Refaz a conta com quem está na call agora e pula a música votada se os votos que ficaram já bastam. Sem música atual (o player se
    recupera de uma falha) só tira os votos de quem saiu."""
    if not player.votes.ballots:
        return

    listeners = call_listeners(player)
    if listeners is None:
        return

    track_id = player.votes.track_id if player.current is None else player.current.unique_id
    eligible = eligible_voters(listeners)
    player.votes = recount(player.votes, track_id, eligible)

    if player.current is not None and not player.locked and tally(player.votes, Action.SKIP, eligible).passed:
        await skip_by_vote(player, track_id)


class SkipMixin:
    skip_back_cd = commands.CooldownMapping.from_cooldown(4, 13, commands.BucketType.member)

    skip_back_mc = commands.MaxConcurrency(1, per=commands.BucketType.member, wait=False)

    @check_stage_topic()
    @check_yt_cooldown()
    @is_requester()
    @check_queue_loading()
    @check_voice()
    @pool_command(
        name="skip",
        aliases=["n", "s", "next", "pular"],
        cooldown=skip_back_cd,
        max_concurrency=skip_back_mc,
        extras={"flags": case_sensitive_args},
        only_voiced=True,
    )
    async def skip_legacy(self, ctx: CustomContext, *, flags: str = ""):
        args, unknown = ctx.command.extras["flags"].parse_known_args(flags.split())

        await self.skip.callback(self=self, inter=ctx, query=" ".join(unknown), case_sensitive=args.casesensitive)

    @check_stage_topic()
    @check_yt_cooldown()
    @is_requester()
    @check_queue_loading()
    @has_source()
    @check_voice()
    @commands.slash_command(
        description=localized("cmd.skipto.description"),
        extras={"only_voiced": True},
        cooldown=skip_back_cd,
        max_concurrency=skip_back_mc,
    )
    @commands.contexts(guild=True)
    async def skipto(
        self,
        inter: disnake.ApplicationCommandInteraction,
        query: str = commands.Param(
            name=localized("cmd.skipto.opt.name.name"), description=localized("cmd.skipto.opt.name.description")
        ),
        case_sensitive: bool = commands.Param(
            name=localized("cmd.skipto.opt.exact_name.name"),
            default=False,
            description=localized("cmd.skipto.opt.exact_name.description"),
        ),
    ):
        await self.skip.callback(self=self, inter=inter, query=query, case_sensitive=case_sensitive)

    @check_stage_topic()
    @check_yt_cooldown()
    @is_requester()
    @check_queue_loading()
    @has_player()
    @check_voice()
    @commands.slash_command(
        description=localized("cmd.skip.description"),
        extras={"only_voiced": True},
        cooldown=skip_back_cd,
        max_concurrency=skip_back_mc,
    )
    @commands.contexts(guild=True)
    async def skip(
        self,
        inter: disnake.ApplicationCommandInteraction,
        *,
        query: str = commands.Param(
            name=localized("cmd.skip.opt.name.name"),
            description=localized("cmd.skip.opt.name.description"),
            default=None,
        ),
        play_only: str = commands.Param(
            name=localized("cmd.skip.opt.play_only.name"),
            choices=[disnake.OptionChoice(localized("cmd.skip.opt.play_only.choice.yes"), "yes")],
            description=localized("cmd.skip.opt.play_only.description"),
            default="no",
        ),
        case_sensitive: bool = commands.Param(
            name=localized("cmd.skip.opt.exact_name.name"),
            default=False,
            description=localized("cmd.skip.opt.exact_name.description"),
        ),
    ):
        try:
            bot = inter.music_bot
            guild = inter.music_guild
        except AttributeError:
            bot = inter.bot
            guild = bot.get_guild(inter.guild_id)

        player: LavalinkPlayer = bot.music.players[inter.guild_id]

        ephemeral = await self.is_jukebox_channel(inter)

        interaction = None

        if query:
            try:
                index = queue_track_index(inter, bot, query, case_sensitive=case_sensitive)[0][0]
            except IndexError:
                raise GenericError(await guild_text(bot, inter.guild, "legacy.queue.no_match_name", query=query))

            if player.queue:
                track: LavalinkTrack = player.queue[index]
                player.queue.append(player.last_track or player.current)
            else:
                track: LavalinkTrack = player.queue_autoplay[index]
                index += 1
                player.queue_autoplay.appendleft(player.last_track or player.current)

            player.last_track = None

            if player.loop == "current":
                player.loop = False

            if play_only == "yes":
                if track.autoplay:
                    del player.queue_autoplay[index]
                    player.queue_autoplay.appendleft(track)
                else:
                    del player.queue[index]
                    player.queue.appendleft(track)

            elif index > 0:
                if track.autoplay:
                    player.queue_autoplay.rotate(0 - index)
                else:
                    player.queue.rotate(0 - index)

            player.set_command_log(emoji="⤵️", text=f"{inter.author.mention} pulou para a música atual.")

            embed = disnake.Embed(
                color=self.bot.get_color(guild.me),
                description=await guild_text(
                    bot,
                    guild,
                    "legacy.skip.to_song",
                    user=inter.author.mention,
                    link=md_link(track.title, track.uri or track.search_uri, limit=43),
                    controller=player.controller_link,
                ),
            )

            try:
                if bot.user.id != self.bot.user.id:
                    embed.set_footer(
                        text=f"Bot selecionado: {bot.user.display_name}", icon_url=bot.user.display_avatar.url
                    )
            except AttributeError:
                pass

            if isinstance(inter, disnake.MessageInteraction) and inter.data.custom_id == "queue_track_selection":
                await inter.response.edit_message(embed=embed, view=None)
            elif (
                not isinstance(inter, (CustomContext, disnake.ApplicationCommandInteraction))
                and inter.data.custom_id == "musicplayer_queue_dropdown"
            ):
                await inter.response.defer()
            else:
                await inter.send(embed=embed, ephemeral=ephemeral)

        else:
            if isinstance(inter, disnake.MessageInteraction):
                player.set_command_log(text=f"{inter.author.mention} pulou a música.", emoji="⏭️")
                if not inter.response.is_done():
                    try:
                        await inter.response.defer()
                    except Exception:
                        pass
                interaction = inter
            else:
                player.set_command_log(emoji="⏭️", text=f"{inter.author.mention} pulou a música.")

                embed = disnake.Embed(
                    color=self.bot.get_color(guild.me),
                    description=await guild_text(
                        bot,
                        guild,
                        "legacy.skip.song",
                        user=inter.author.mention,
                        link=md_link(player.current.title, player.current.uri or player.current.search_uri, limit=43),
                        controller=player.controller_link,
                    ),
                )

                try:
                    if bot.user.id != self.bot.user.id:
                        embed.set_footer(
                            text=f"Bot selecionado: {bot.user.display_name}", icon_url=bot.user.display_avatar.url
                        )
                except AttributeError:
                    pass

                await inter.send(embed=embed, ephemeral=ephemeral)

            if player.loop == "current":
                player.loop = False

        try:
            (player.current or player.last_track).info["extra"]["track_loops"] = 0
        except AttributeError:
            pass

        await player.track_end(ignore_track_loop=True)
        player.ignore_np_once = True
        await player.process_next(inter=interaction)

    @check_yt_cooldown()
    @check_stage_topic()
    @is_dj()
    @check_queue_loading()
    @has_player()
    @check_voice()
    @pool_command(
        name="back",
        aliases=["b", "voltar"],
        only_voiced=True,
        cooldown=skip_back_cd,
        max_concurrency=skip_back_mc,
    )
    async def back_legacy(self, ctx: CustomContext):
        await self.back.callback(self=self, inter=ctx)

    @check_stage_topic()
    @is_dj()
    @has_player()
    @check_queue_loading()
    @check_voice()
    @commands.max_concurrency(1, commands.BucketType.member)
    @commands.slash_command(
        description=localized("cmd.back.description"),
        extras={"only_voiced": True},
        cooldown=skip_back_cd,
        max_concurrency=skip_back_mc,
    )
    @commands.contexts(guild=True)
    async def back(self, inter: disnake.ApplicationCommandInteraction):
        try:
            bot = inter.music_bot
        except AttributeError:
            bot = inter.bot

        player: LavalinkPlayer = bot.music.players[inter.guild_id]

        def nothing_before() -> bool:
            return not len(player.queue) and (player.keep_connected or not len(player.played))

        if getattr(player, "radio_mode", None) is not None and nothing_before():
            # em R não há música anterior (o ao vivo não entra no histórico): a rádio segue, sem passo de confirmação
            raise GenericError(await guild_text(bot, inter.guild, "legacy.queue.no_played"))

        if not await confirm_leave_radio(
            self.bot.pool, bot, inter, player, stopped_key="jukebox.radio.leave.stopped_plain"
        ):
            return  # ⏮ em R é um pedido de música: passa pela porta (Sentinela Minor 1)

        if nothing_before():
            # a rádio parou na confirmação e não há o que voltar: nada de "voltou ao início" sem música
            if player.current is None:
                raise GenericError(await guild_text(bot, inter.guild, "legacy.queue.no_played"))
            await player.seek(0)
            await self.interaction_message(inter, "voltou para o início da música.", emoji="⏪")
            return

        try:
            track = player.played.pop()
        except Exception:
            track = player.queue.pop()

        if not track and player.autoplay:
            try:
                track = player.queue_autoplay.pop()
            except Exception:
                pass

        if player.current and not is_live(player.current):  # a faixa ao vivo nunca volta à fila [m1]
            if player.current.autoplay:
                if player.autoplay:
                    player.queue_autoplay.appendleft(player.current)
            else:
                player.queue.appendleft(player.current)

        player.last_track = None

        player.queue.appendleft(track)

        if isinstance(inter, disnake.MessageInteraction):
            interaction = inter
            player.set_command_log(text=f"{inter.author.mention} voltou para a música atual.", emoji="⏮️")
            if not inter.response.is_done():  # o passo de confirmação do modo rádio pode já ter respondido
                await inter.response.defer()
        else:
            interaction = None

            t = player.queue[0]

            txt = [
                "voltou para a música atual.",
                f"⏮️ **⠂{inter.author.mention} voltou para a música:\n╰{md_link(t.title, t.uri or t.search_uri, limit=43)}**",
            ]

            await self.interaction_message(inter, txt, emoji="⏮️", store_embed=True)

        if player.loop == "current":
            player.loop = False

        player.ignore_np_once = True

        if not player.current:
            await player.process_next(inter=interaction)
        else:
            player.is_previows_music = True
            await player.track_end()
            await player.process_next(inter=interaction, force_np=True)

    @check_stage_topic()
    @check_queue_loading()
    @has_source()
    @check_voice()
    @commands.slash_command(description=localized("cmd.voteskip.description"), extras={"only_voiced": True})
    @commands.contexts(guild=True)
    async def voteskip(self, inter: disnake.ApplicationCommandInteraction):
        try:
            bot = inter.music_bot
        except AttributeError:
            bot = inter.bot

        player: LavalinkPlayer = bot.music.players[inter.guild_id]
        track = player.current
        if track is None:
            raise NoSource()  # a música acabou entre a checagem e aqui

        tr = player.tr  # o idioma do servidor já carregado: nada espera o banco antes da resposta

        listeners = call_listeners(player)
        if listeners is None:
            raise GenericError(tr("legacy.skip.reconnecting"))

        eligible = eligible_voters(listeners)
        result = cast(player.votes, track.unique_id, Action.SKIP, inter.author.id, eligible)
        player.votes = result.votes

        if result.over:
            raise GenericError(tr("legacy.skip.vote_passed"))
        if not result.allowed:
            raise GenericError(tr("jukebox.radio.vote.not_eligible"))
        if result.repeated and not result.passed:
            raise GenericError(tr("legacy.skip.already_voted"))
        if result.passed:
            leave_repeat(player, track.unique_id)  # já decidido: se a música acabar durante a resposta, ela não volta

        try:
            count = {"votes": result.given, "needed": result.needed}
            txt = [
                tr("legacy.skip.voted_log", **count),
                tr("legacy.skip.voted", user=inter.author.mention, **count),
            ]
            await self.interaction_message(inter, txt, emoji="✋")
        finally:
            if result.passed:  # o voto já contou: uma resposta que falhou não segura a música
                await skip_by_vote(player, track.unique_id, result.votes)

    @commands.Cog.listener("on_voice_state_update")
    async def skip_vote_recount(self, member: disnake.Member, before: disnake.VoiceState, after: disnake.VoiceState):
        """Entrar, sair, ensurdecer e voltar a ouvir mudam quem vota e quantos votos bastam."""
        if (before.channel, before.deaf, before.self_deaf) == (after.channel, after.deaf, after.self_deaf):
            return

        player = self.bot.music.players.get(member.guild.id)
        if player is None:
            return
        if before.channel != after.channel or after.deaf or after.self_deaf:
            # vale também com o bot fora da call, quando não há como recontar
            player.votes = drop(player.votes, member.id)
        await recheck_votes(player)

    @commands.Cog.listener("on_wavelink_track_start")
    async def skip_vote_on_start(self, player: LavalinkPlayer):
        """A mesma música recomeçou depois de uma falha: os votos podem ter bastado enquanto nada podia ser pulado. Outra zera a conta."""
        await recheck_votes(player)
