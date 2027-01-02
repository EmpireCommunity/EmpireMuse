# -*- coding: utf-8 -*-

from typing import Union

import disnake
from disnake.ext import commands

from empiremuse.utils.music.guild_text import guild_text
from empiremuse.utils.music.live_mark import is_live, without_live
from empiremuse.i18n import localized
from empiremuse.music_cog.player_control import Reply, actor_of, control_of, finish, seen_track, vote_lines
from empiremuse.player.results import Refused, Result, Voted
from empiremuse.utils.db import DBModel
from empiremuse.utils.music.checks import (
    check_voice,
    has_player,
    check_queue_loading,
)
from empiremuse.utils.music.errors import (
    GenericError,
)
from empiremuse.utils.music.saved_queue import store_saved_queue
from empiremuse.utils.music.models import (
    LavalinkPlayer,
)
from empiremuse.utils.others import (
    CustomContext,
    pool_command,
)

# O corpo da classe usa estes nomes, então eles precisam existir neste módulo.
from empiremuse.music_cog.shared import (
    queue_manipulation_cd,
    remove_mc,
)
from empiremuse.utils.music.converters import md_link


class PlayerSessionMixin:
    jukebox_thread_cd = commands.CooldownMapping.from_cooldown(1, 120, commands.BucketType.guild)

    async def create_jukebox_thread(self, inter: Union[disnake.ApplicationCommandInteraction, CustomContext]):
        try:
            bot = inter.music_bot
            guild = inter.music_guild
        except AttributeError:
            bot = inter.bot
            guild = inter.guild

        if not self.bot.intents.message_content:
            raise GenericError(await guild_text(bot, guild, "legacy.session.no_message_content"))

        player: LavalinkPlayer = bot.music.players[guild.id]

        if player.static:
            raise GenericError(await guild_text(bot, guild, "legacy.session.jukebox_configured"))

        if player.has_thread:
            raise GenericError(await guild_text(bot, guild, "legacy.session.thread_active"))

        if not isinstance(player.text_channel, disnake.TextChannel):
            raise GenericError(await guild_text(bot, guild, "legacy.session.channel_incompatible"))

        if not player.controller_mode:
            raise GenericError(await guild_text(bot, guild, "legacy.session.skin_incompatible"))

        if not player.text_channel.permissions_for(guild.me).send_messages:
            raise GenericError(
                await guild_text(
                    bot,
                    guild,
                    "legacy.session.no_send_permission",
                    bot=bot.user.mention,
                    channel=player.text_channel.mention,
                )
            )

        if not player.text_channel.permissions_for(guild.me).create_public_threads:
            raise GenericError(
                await guild_text(bot, guild, "legacy.session.no_thread_permission", bot=bot.user.mention)
            )

        if not [
            m
            for m in player.guild.me.voice.channel.members
            if not m.bot and player.text_channel.permissions_for(m).send_messages_in_threads
        ]:
            raise GenericError(
                await guild_text(
                    bot,
                    guild,
                    "legacy.session.no_thread_members",
                    voice=player.channel_id,
                    channel=player.text_channel.mention,
                )
            )

        await inter.response.defer(ephemeral=True)

        thread = await player.message.create_thread(name=f"{bot.user.name} temp. jukebox", auto_archive_duration=10080)

        txt = [
            "Ativou o sistema de thread/conversa temporária para pedido de música.",
            f"💬 **⠂{inter.author.mention} criou uma {md_link('thread/conversa', thread.jump_url, code=False)} temporária para pedido de música.**",
        ]

        await self.interaction_message(inter, txt, emoji="💬", defered=True, force=True)

    @has_player()
    @check_voice()
    @commands.user_command(
        name=disnake.Localized("Add DJ", data={disnake.Locale.pt_BR: "Adicionar DJ"}), extras={"only_voiced": True}
    )
    async def adddj_u(self, inter: disnake.UserCommandInteraction):
        await self.add_dj(interaction=inter, user=inter.target)

    @has_player()
    @check_voice()
    @pool_command(
        name="adddj",
        aliases=["adj"],
        only_voiced=True,
    )
    async def add_dj_legacy(self, ctx: CustomContext, user: disnake.Member):
        await self.add_dj.callback(self=self, inter=ctx, user=user)

    @has_player()
    @check_voice()
    @commands.slash_command(
        description=localized("cmd.add_dj.description"),
        extras={"only_voiced": True},
    )
    @commands.contexts(guild=True)
    async def add_dj(
        self,
        inter: disnake.ApplicationCommandInteraction,
        *,
        user: disnake.User = commands.Param(
            name=localized("cmd.add_dj.opt.member.name"), description=localized("cmd.add_dj.opt.member.description")
        ),
    ):
        error_text = None

        try:
            bot = inter.music_bot
            guild = inter.music_guild
            channel = bot.get_channel(inter.channel.id)
        except AttributeError:
            bot = inter.bot
            guild = inter.guild
            channel = inter.channel

        player: LavalinkPlayer = bot.music.players[guild.id]

        user = guild.get_member(user.id)

        if user.bot:
            error_text = "**Você não pode adicionar um bot na lista de DJ's.**"
        elif user == inter.author:
            error_text = "**Você não pode adicionar a si mesmo na lista de DJ's.**"
        elif user.guild_permissions.manage_channels:
            error_text = f"você não pode adicionar o membro {user.mention} na lista de DJ's (ele(a) possui permissão de **gerenciar canais**)."

        if error_text:
            raise GenericError(error_text)

        # quem pode nomear (staff, mover membros ou o cargo DJ) é o serviço que decide (núcleo 4b)
        reply = Reply(self, inter)
        result = await control_of(self).name_dj(actor_of(inter), user.id, add=True, on_wait=reply.wait)
        if isinstance(result, Refused) and result.fields.get("reason") == "already_named":
            raise GenericError(f"**O membro {user.mention} já está na lista de DJ's**")
        await finish(inter, player, result)

        text = [
            f"adicionou {user.mention} à lista de DJ's.",
            f"🎧 **⠂{inter.author.mention} adicionou {user.mention} na lista de DJ's.**",
        ]

        if not reply.deferred and (
            (player.static and channel == player.text_channel)
            or isinstance(inter.application_command, commands.InvokableApplicationCommand)
        ):
            await inter.send(f"{user.mention} adicionado à lista de DJ's!{player.controller_link}")

        await reply.message(text, emoji="🎧")

    @has_player()
    @check_voice()
    @commands.slash_command(
        description=localized("cmd.remove_dj.description"),
        extras={"only_voiced": True},
    )
    @commands.contexts(guild=True)
    async def remove_dj(
        self,
        inter: disnake.ApplicationCommandInteraction,
        *,
        user: disnake.User = commands.Param(
            name=localized("cmd.remove_dj.opt.member.name"),
            description=localized("cmd.remove_dj.opt.member.description"),
        ),
    ):
        try:
            bot = inter.music_bot
            guild = inter.music_guild
            channel = bot.get_channel(inter.channel.id)
        except AttributeError:
            bot = inter.bot
            guild = inter.guild
            channel = inter.channel

        player: LavalinkPlayer = bot.music.players[guild.id]

        user = guild.get_member(user.id)

        # tira das duas listas (a nomeada e a automática); quem pode é o serviço que decide (núcleo 4b)
        reply = Reply(self, inter)
        result = await control_of(self).name_dj(actor_of(inter), user.id, add=False, on_wait=reply.wait)
        reason = result.fields.get("reason") if isinstance(result, Refused) else None
        if reason == "creator":
            raise GenericError(
                await guild_text(bot, inter.guild, "legacy.session.member_is_creator", user=user.mention)
            )
        if reason == "not_named":
            raise GenericError(await guild_text(bot, inter.guild, "legacy.session.member_not_dj", user=user.mention))
        await finish(inter, player, result)

        text = [
            f"removeu {user.mention} da lista de DJ's.",
            f"🎧 **⠂{inter.author.mention} removeu {user.mention} da lista de DJ's.**",
        ]

        if not reply.deferred and (
            (player.static and channel == player.text_channel)
            or isinstance(inter.application_command, commands.InvokableApplicationCommand)
        ):
            await inter.send(f"{user.mention} adicionado à lista de DJ's!{player.controller_link}")

        await reply.message(text, emoji="🎧")

    @has_player(allow_radio=True)
    @check_voice()
    @pool_command(
        name="commandlog",
        aliases=["cmdlog", "cl"],
        only_voiced=True,
    )
    async def command_log_legacy(self, ctx: CustomContext):
        await self.command_log.callback(self=self, inter=ctx)

    @has_player(check_node=False, allow_radio=True)
    @check_voice()
    @commands.slash_command(description=localized("cmd.command_log.description"), extras={"only_voiced": True})
    @commands.contexts(guild=True)
    async def command_log(self, inter: disnake.ApplicationCommandInteraction):
        try:
            bot = inter.music_bot
        except AttributeError:
            bot = inter.bot

        player: LavalinkPlayer = bot.music.players[inter.guild_id]

        if not player.command_log_list:
            raise GenericError(await guild_text(bot, inter.guild, "legacy.session.log_empty"))

        embed = disnake.Embed(
            description="### Log de comandos:\n"
            + "\n\n".join(f"{i['emoji']} ⠂{i['text']}\n<t:{int(i['timestamp'])}:R>" for i in player.command_log_list),
            color=player.guild.me.color,
        )

        if isinstance(inter, CustomContext):
            await inter.reply(embed=embed)
        else:
            await inter.send(embed=embed, ephemeral=True)

    @has_player()
    @check_voice()
    @pool_command(
        name="stop",
        aliases=["leave", "parar"],
        only_voiced=True,
    )
    async def stop_legacy(self, ctx: CustomContext):
        await self.stop.callback(self=self, inter=ctx)

    @has_player(check_node=False)
    @check_voice()
    @commands.slash_command(description=localized("cmd.stop.description"), extras={"only_voiced": True})
    @commands.contexts(guild=True)
    async def stop(self, inter: disnake.ApplicationCommandInteraction):
        try:
            bot = inter.music_bot
            guild = inter.music_guild
            inter_destroy = inter if bot.user.id == self.bot.user.id else None
        except AttributeError:
            bot = inter.bot
            guild = inter.guild
            inter_destroy = inter

        player: LavalinkPlayer = bot.music.players[inter.guild_id]
        seen = seen_track(inter, player)

        try:
            ephemeral = player.text_channel.id == inter.channel_id and player.static
        except Exception:
            ephemeral = player.static
        reply = Reply(self, inter, ephemeral=bool(ephemeral))

        async def announce(result: Result) -> None:
            await self.announce_stop(reply, bot, guild, player, result)

        # o botão "Parar e sair da call" do player chega aqui também: a mesma regra (núcleo 4b)
        ui = inter_destroy if isinstance(inter, disnake.MessageInteraction) else None
        result = await control_of(self).stop(
            actor_of(inter), expected_track=seen, announce=announce, on_wait=reply.wait, ui=ui
        )
        await finish(inter, player, result, action="stop")

    async def announce_stop(self, reply: Reply, bot, guild, player: LavalinkPlayer, result: Result):
        inter = reply.inter
        if isinstance(result, Voted):
            await reply.message(vote_lines(player.tr, result, inter.author.mention), emoji="✋")
            return

        player.set_command_log(text=f"{inter.author.mention} **parou o player!**", emoji="🛑", controller=True)

        self.bot.pool.song_select_cooldown.get_bucket(inter).update_rate_limit()

        if isinstance(inter, disnake.MessageInteraction):
            return

        embed = disnake.Embed(
            color=self.bot.get_color(guild.me), description=f"🛑 **⠂{inter.author.mention} parou o player.**"
        )

        try:
            if bot.user.id != self.bot.user.id:
                embed.set_footer(text=f"Bot selecionado: {bot.user.display_name}", icon_url=bot.user.display_avatar.url)
        except AttributeError:
            pass

        await reply.send(embed)

    @check_queue_loading()
    @has_player()
    @check_voice()
    @pool_command(
        name="savequeue",
        aliases=["sq", "salvarfila"],
        only_voiced=True,
        cooldown=queue_manipulation_cd,
        max_concurrency=remove_mc,
    )
    async def savequeue_legacy(self, ctx: CustomContext):
        await self.save_queue.callback(self=self, inter=ctx)

    @check_queue_loading()
    @has_player()
    @check_voice()
    @commands.slash_command(
        description=localized("cmd.save_queue.description"),
        extras={"only_voiced": True},
        cooldown=queue_manipulation_cd,
        max_concurrency=remove_mc,
    )
    @commands.contexts(guild=True)
    async def save_queue(self, inter: disnake.ApplicationCommandInteraction):
        try:
            bot = inter.music_bot
            guild = inter.music_guild
        except AttributeError:
            bot = inter.bot
            guild = bot.get_guild(inter.guild_id)

        read_at = bot.pool.erasure_tombstones.now()
        player: LavalinkPlayer = bot.music.players[inter.guild_id]

        tracks = []

        # a faixa ao vivo da Jukebox nunca vai para a fila salva (o ``track.id`` tem a ficha do relay) [m1]
        if player.current and not is_live(player.current):
            player.current.info["id"] = player.current.id
            if player.current.playlist:
                player.current.info["playlist"] = {
                    "name": player.current.playlist_name,
                    "url": player.current.playlist_url,
                }
            tracks.append(player.current.info)

        for t in without_live(player.queue):
            t.info["id"] = t.id
            if t.playlist:
                t.info["playlist"] = {"name": t.playlist_name, "url": t.playlist_url}
            tracks.append(t.info)

        if len(tracks) < 3:
            raise GenericError(await guild_text(bot, guild, "legacy.session.save_min"))

        await inter.response.defer(ephemeral=True)  # antes da vez, que pode demorar mais que a interação

        async with bot.pool.user_locks.lock(inter.author.id):  # a vez do apagamento e da cifra da subida
            erased = bot.pool.erasure_tombstones.stale(inter.author.id, read_at)
            if not erased:
                await store_saved_queue(inter.author.id, tracks, inter.guild_id, disnake.utils.utcnow(), inter.guild)
        if erased:
            raise GenericError(await guild_text(bot, guild, "erasure.erased_while_saving"))

        global_data = await self.bot.get_global_data(guild.id, db_name=DBModel.guilds)

        try:
            slashcmd = (
                f"</play:"
                + str(self.bot.get_global_command_named("play", cmd_type=disnake.ApplicationCommandType.chat_input).id)
                + ">"
            )
        except AttributeError:
            slashcmd = "/play"

        embed = disnake.Embed(
            color=bot.get_color(guild.me),
            description=await guild_text(
                bot,
                guild,
                "legacy.session.queue_saved",
                user=inter.author.mention,
                count=len(tracks),
                command=slashcmd,
                prefix=global_data["prefix"] or self.bot.default_prefix,
                legacy=self.play_legacy.name,
            ),
        )

        embed.set_footer(text=await guild_text(bot, guild, "legacy.session.saved_footer"))

        if isinstance(inter, CustomContext):
            await inter.reply(embed=embed)
        else:
            await inter.edit_original_response(embed=embed)
