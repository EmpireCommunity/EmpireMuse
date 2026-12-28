# -*- coding: utf-8 -*-
import logging
import asyncio
from collections.abc import Callable
from typing import Optional, Union

import aiohttp
import disnake
from disnake.ext import commands

import empiremuse.wavelink as wavelink
from empiremuse.logs.context import guild_extra
from empiremuse.player.preparing import request_of
from empiremuse.rules.skins import saved_player_skins
from empiremuse.rules.voice_status import resolve_voice_status
from empiremuse.utils.client import BotCore
from empiremuse.utils.db import DBModel
from empiremuse.utils.jukebox_panel import fetch_panel_message, player_hides_or_unknown, player_voice_channel
from empiremuse.utils.user_docs import change_user_doc
from empiremuse.utils.music.skin_store import load_custom_skins
from empiremuse.utils.music.models import (
    LavalinkPlayer,
)
from empiremuse.utils.others import (
    CustomContext,
)

logger = logging.getLogger("empiremuse.player")

PRIVACY_RERENDER_DEBOUNCE_S = 1.5  # várias mudanças de permissão seguidas viram um redesenho só


PRIVACY_RERENDER_ATTEMPTS = 3  # uma virada que ainda não saiu na mensagem tenta de novo, com espera, até aqui


async def _privacy_wait() -> None:
    """A espera do redesenho: os testes a trocam por um evento, sem relógio."""
    await asyncio.sleep(PRIVACY_RERENDER_DEBOUNCE_S)


class PlayerLifecycleMixin:
    def _schedule_privacy_rerender(self, player: LavalinkPlayer) -> None:
        """O player refresca a mensagem quando a visibilidade da call muda (D10).

        Só age se a regra ``player_hides_or_unknown`` (a do sinal desenhado) virou desde o último desenho; um redesenho já agendado vale por todos
        os gatilhos seguintes (um por player) e o resultado é conferido de novo no fim da espera.
        """
        if player.is_closing or not self._privacy_flipped(player):
            return
        task = getattr(player, "privacy_rerender_task", None)
        if task is not None and not task.done():
            return
        player.privacy_rerender_task = asyncio.get_running_loop().create_task(self._privacy_rerender(player))

    @staticmethod
    def _privacy_flipped(player: LavalinkPlayer) -> bool:
        rendered = getattr(player, "details_hidden_rendered", None)
        # a mesma regra do sinal desenhado: uma regra que falha conta como esconder e agenda o redesenho
        return rendered is not None and rendered != player_hides_or_unknown(player)

    async def _privacy_rerender(self, player: LavalinkPlayer) -> None:
        """Espera o debounce e redesenha; depois de cada desenho confere de novo (a call pode ter mudado outra vez, ou o
        desenho não saiu) e repete, sempre depois de nova espera e no máximo ``PRIVACY_RERENDER_ATTEMPTS`` vezes.

        Esgotadas as tentativas com a virada ainda por sair (inclusive uma que chegou durante a última, quando os gatilhos
        são descartados porque esta tarefa ainda vive), ``player.update`` pede o redesenho ao atualizador da mensagem. A
        conferência final não tem ``await`` antes de a tarefa terminar, então nenhum gatilho cai entre ela e o fim.
        """
        try:
            for _ in range(PRIVACY_RERENDER_ATTEMPTS):
                await _privacy_wait()
                if player.is_closing or not self._privacy_flipped(player):
                    return
                await player.invoke_np()
            if not player.is_closing and self._privacy_flipped(player):
                player.update = True
        except Exception:
            logger.exception(
                "Falha ao redesenhar o player depois da mudança da call",
                extra=guild_extra(getattr(player, "guild_id", None)),
            )
            if not player.is_closing and self._privacy_flipped(player):
                player.update = True  # a virada segue pendente: o atualizador da mensagem refaz

    @commands.Cog.listener("on_guild_channel_update")
    async def privacy_channel_update(self, before: disnake.abc.GuildChannel, after: disnake.abc.GuildChannel) -> None:
        """As permissões do canal de voz do player mudaram: a call pode ter ficado privada (ou pública).

        Do mais barato ao mais caro: o evento chega por qualquer canal de qualquer servidor, então primeiro o player do
        servidor, depois o id da call e só no fim a comparação dos ``overwrites``.
        """
        player = self.bot.music.players.get(after.guild.id)
        voice = player_voice_channel(player) if player else None
        if voice is None or voice.id != after.id or before.overwrites == after.overwrites:
            return
        self._schedule_privacy_rerender(player)

    @commands.Cog.listener("on_guild_role_update")
    async def privacy_role_update(self, before: disnake.Role, after: disnake.Role) -> None:
        """As permissões do ``@everyone`` mudaram: vale para a call de que o player participa."""
        if not after.is_default() or before.permissions == after.permissions:
            return
        player = self.bot.music.players.get(after.guild.id)
        if player:
            self._schedule_privacy_rerender(player)

    @staticmethod
    def log_request(
        player: LavalinkPlayer, inter, placed: str, *, text: str, emoji: str, ephemeral: bool, warning: str
    ):
        """O que o player diz do pedido que acabou de entrar na fila, antes de tocar."""
        if not player.current:
            if warning:
                player.set_command_log(emoji="⚠️", text=warning)
        elif placed == "now":
            player.set_command_log(
                emoji="▶️", text=f"{inter.author.mention} adicionou a música atual para tocar imediatamente."
            )
        elif ephemeral:
            player.set_command_log(text=text, emoji=emoji)

    async def remember_request(self, user_id: int, reg_query: dict, read_at: float) -> None:
        """Põe o pedido nas músicas recentes da pessoa. ``read_at``: a hora em que quem chamou leu o documento dela (``None`` =
        desconhecida, falha fechado)."""
        if not reg_query or not reg_query.get("url"):  # sem link não há o que tocar de novo
            return

        def remember(doc: dict) -> None:
            try:
                doc["last_tracks"].remove(reg_query)
            except ValueError:  # ainda não estava nas recentes
                pass

            if len(doc["last_tracks"]) > 6:
                doc["last_tracks"].pop(0)

            doc["last_tracks"].append(reg_query)

        # relido sob o lock do usuário (gancho a): um apagamento depois de ``read_at`` descarta, e o resto do documento não regride
        await change_user_doc(self.bot, user_id, remember, read_at=read_at)

    async def create_player(
        self,
        inter: Union[
            disnake.Message,
            disnake.MessageInteraction,
            disnake.ApplicationCommandInteraction,
            CustomContext,
            disnake.ModalInteraction,
        ],
        bot: BotCore,
        guild: disnake.Guild,
        channel: Union[disnake.TextChannel, disnake.VoiceChannel, disnake.Thread],
        guild_data: dict = None,
        message_inter=None,
        node: wavelink.Node = None,
        modal_message_id: int = None,
    ):
        """O player novo de um comando: o ``build_player`` com o que só o ``inter`` sabe (a mensagem que vira o player)."""
        control = self.bot.pool.player_control
        request = request_of(inter)
        created = None

        def remember(new: LavalinkPlayer) -> None:
            nonlocal created
            created = new

        try:
            async with control.creating(guild.id):  # um player novo por vez no servidor
                if (player := bot.music.players.get(guild.id)) is not None:
                    control.preparing.mark(player, request)
                    return player
                player = await self.build_player(
                    inter.author, bot, guild, channel, guild_data=guild_data, node=node, on_created=remember
                )
                control.preparing.mark(player, request, made=player is created)

            if not player.static and player.text_channel:
                if message_inter and inter.bot != bot:
                    player.message = message_inter
                elif modal_message_id:
                    try:
                        player.message = await player.text_channel.fetch_message(modal_message_id)
                    except Exception:
                        pass

                if not player.has_thread:
                    player.message = None
                else:
                    await self.thread_jukebox(message_inter.thread, reopen=True, bot=bot)

            return player
        except BaseException:
            # A remoção também toma a vaga de criação. Só o criador pode desfazer o player.
            if created is not None:
                control.preparing.mark(created, request, made=True)
                await control.preparing.finish(request, refused=True)
            raise

    async def build_player(
        self,
        member: disnake.Member,
        bot: BotCore,
        guild: disnake.Guild,
        channel: Union[disnake.TextChannel, disnake.VoiceChannel, disnake.Thread],
        *,
        guild_data: dict = None,
        node: wavelink.Node = None,
        on_created: Optional[Callable[[LavalinkPlayer], None]] = None,
    ) -> LavalinkPlayer:
        """Cria o player de ``bot`` para a call de ``member``, sem conectar. ``channel``: onde ele escreve se não há canal da Jukebox.
        ``on_created``: chamado assim que o player é registrado, só se esta chamada o criou (não se outra o criou nas leituras)."""
        if not guild_data:
            guild_data = await bot.get_data(guild.id, db_name=DBModel.guilds)

        static_player = guild_data["player_controller"]

        if not node:
            node = await self.get_best_node(bot)

        global_data = await bot.get_global_data(guild.id, db_name=DBModel.guilds)
        voice_status = resolve_voice_status(global_data)

        try:
            vc = member.voice.channel
        except AttributeError:
            vc = None

        # Q1 (2.3) em cada nível antes do recuo: ``None`` = nunca escolhido = o padrão do registro (a Jukebox Texto).
        skin, static_skin = saved_player_skins(static_player, global_data)

        try:
            invite = global_data["listen_along_invites"][str(vc.id)]
        except AttributeError, KeyError:
            invite = ""

        if invite:
            try:
                invite = (await bot.fetch_invite(invite)).url
            except disnake.NotFound:
                invite = None
            except Exception:
                logger.exception("Falha em create_player", extra=guild_extra(vc.guild.id if vc else None))
            else:
                try:
                    if invite.channel.id != vc.id:
                        invite = None
                except AttributeError:
                    pass

        if invite is None:
            try:
                del global_data["listen_along_invites"][str(vc.id)]
            except KeyError:
                pass
            else:
                logger.debug(
                    "Removendo invite: %s%s",
                    invite,
                    f" (servidor {vc.guild.id}, canal {vc.id})" if vc else "",
                    extra=guild_extra(vc.guild.id if vc else None),
                )
                await self.bot.update_global_data(guild.id, global_data, db_name=DBModel.guilds)

        guild_id = guild.id

        skins = await load_custom_skins(bot, guild_id, global_data)

        static_channel = None

        if static_player["channel"]:
            try:
                static_channel = bot.get_channel(int(static_player["channel"])) or await bot.fetch_channel(
                    int(static_player["channel"])
                )
            except disnake.Forbidden:
                pass
            except disnake.NotFound:
                await self.reset_controller_db(guild.id, guild_data, bot=bot)

            allowed_channel = None

            for ch in (static_channel, channel):
                if not ch:
                    continue

                if isinstance(ch, disnake.Thread):
                    if not ch.parent:
                        await self.reset_controller_db(guild.id, guild_data, bot=bot)
                        continue

                    channel_check = ch.parent

                else:
                    channel_check = ch

                bot_perms = channel_check.permissions_for(guild.me)

                if bot_perms.read_message_history:
                    allowed_channel = ch
                    break

                elif bot_perms.manage_permissions:
                    overwrites = {
                        guild.me: disnake.PermissionOverwrite(
                            embed_links=True,
                            send_messages=True,
                            send_messages_in_threads=True,
                            read_messages=True,
                            create_public_threads=True,
                            read_message_history=True,
                            manage_messages=True,
                            manage_channels=True,
                            attach_files=True,
                        )
                    }

                    await channel_check.edit(overwrites=overwrites)
                    allowed_channel = ch
                    break

            channel = allowed_channel

        created = guild_id not in bot.music.players  # sem espera até o ``get_player``, que devolve o que já existe
        player: LavalinkPlayer = bot.music.get_player(
            guild_id=guild_id,
            cls=LavalinkPlayer,
            player_creator=member.id,
            guild=guild,
            channel=channel,
            last_message_id=guild_data["player_controller"]["message_id"],
            node_id=node.identifier,
            static=bool(static_channel),
            skin=bot.pool.check_skin(skin),
            skin_static=bot.pool.check_static_skin(static_skin),
            custom_skin_data=skins.normal,
            custom_skin_static_data=skins.static,
            extra_hints=self.extra_hints,
            restrict_mode=guild_data["enable_restrict_mode"],
            listen_along_invite=invite,
            autoplay=guild_data["autoplay"],
            prefix=global_data["prefix"] or bot.default_prefix,
            stage_title_template=voice_status.template,
        )
        if created and on_created is not None:
            on_created(player)  # antes do que ainda pode falhar: quem pediu já sabe o que desfazer
        player.tr = await bot.pool.i18n.for_guild(guild)
        player.setup_hints()
        player.process_hint()

        # O status do canal vale por padrão em todo servidor (2.1.2): com o bot já no canal, aplica o permanente uma vez, antes
        # do 1º ``update_stage_topic`` do ``_he_track_start``; fora do canal quem aplica é o ``player_vc_disconnect`` ao entrar.
        if guild.me and guild.me.voice:
            await player.apply_permanent_voice_status(voice_status)

        if (vol := int(guild_data["default_player_volume"])) != 100:
            await player.set_volume(vol)

        if not player.message and player.text_channel:
            try:
                if (
                    player.static
                ):  # a mensagem do painel é do bot do painel: o player a recebe ligada a ele (só ele a edita)
                    player.message = await fetch_panel_message(bot.pool, guild_id)
                else:
                    player.message = await player.text_channel.fetch_message(int(static_player["message_id"]))
            except TypeError:
                player.message = None
            except Exception:
                logger.exception("Falha em create_player", extra=guild_extra(getattr(player, "guild_id", None)))
                if (
                    hasattr(player.text_channel, "parent")
                    and isinstance(player.text_channel.parent, disnake.ForumChannel)
                    and str(player.text_channel.id) == static_player["message_id"]
                ):
                    pass
                elif player.static:
                    player.text_channel = None

        return player

    async def _voice_status_follow_move(
        self, player: LavalinkPlayer, before: disnake.VoiceState, after: disnake.VoiceState
    ) -> None:
        """O próprio bot saiu, entrou ou mudou de canal (só com mudança de canal): limpa o canal antigo e a sessão volta ao permanente (2.1.2).

        Relê o documento global do servidor (ele pode ter mudado desde a criação, inclusive pelo painel ou por outro bot do pool).
        Entrar em canal com o status já ligado pela criação, ou com a aplicação da retomada agendada (ela espera o jitter), não reaplica.
        """
        if player.is_closing or before.channel == after.channel:
            return  # mute, deafen e suppress do próprio bot chegam como voice_state no MESMO canal: não mexem na sessão
        try:
            if before.channel:
                await player.disable_voice_status(channel=before.channel)
            entering = before.channel is None
            pending_apply = player.voice_status_apply is not None and not player.voice_status_apply.done()
            if after.channel and not (entering and (player.stage_title_event or pending_apply)):
                global_data = await player.bot.get_global_data(player.guild.id, db_name=DBModel.guilds)
                await player.apply_permanent_voice_status(resolve_voice_status(global_data))
        except Exception:
            logger.exception("Falha em player_vc_disconnect", extra=guild_extra(getattr(player, "guild_id", None)))

    @commands.Cog.listener("on_voice_state_update")
    async def activity_call_entered(
        self, member: disnake.Member, before: disnake.VoiceState, after: disnake.VoiceState
    ) -> None:
        """Quem abriu a Activity antes de entrar na call também recebe o bot."""
        if not member.bot and after.channel is not None and after.channel != before.channel:
            self.bot.pool.player_control.entered_call(member.guild.id, member.id)

    @commands.Cog.listener("on_voice_state_update")
    async def player_vc_disconnect(self, member: disnake.Member, before: disnake.VoiceState, after: disnake.VoiceState):
        try:
            player: LavalinkPlayer = self.bot.music.players[member.guild.id]
        except KeyError:
            return

        if before.channel and not after.channel:
            if player.last_channel != before.channel:
                return

        elif after.channel and not before.channel:
            if player.last_channel != after.channel:
                return

        if member.bot:
            # ignorar outros bots
            if player.bot.user.id == member.id:
                if before.channel and after.channel and before.channel != after.channel:
                    player._last_channel = after.channel
                    player._last_channel_id = after.channel.id
                await self._voice_status_follow_move(player, before, after)
                if before.channel != after.channel:
                    self._schedule_privacy_rerender(player)  # o bot foi movido para outra call

            if player.bot.user.id == member.id and not after.channel:
                await asyncio.sleep(3)

                if player.is_closing:
                    return

                try:
                    player.reconnect_voice_channel_task.cancel()
                except Exception:
                    pass
                player.reconnect_voice_channel_task = player.bot.loop.create_task(player.reconnect_voice_channel())

            return

        if before.channel == after.channel:
            try:
                vc = player.last_channel
                if vc != after.channel:
                    return
            except AttributeError:
                pass
            else:
                if after.channel == vc:
                    try:
                        player.members_timeout_task.cancel()
                    except Exception:
                        pass
                    try:
                        check = any(not m.bot and not (m.voice.deaf or m.voice.self_deaf) for m in vc.members)
                    except Exception:
                        check = False
                    player.start_members_timeout(check=check)
            return

        try:
            player.members_timeout_task.cancel()
            player.members_timeout_task = None
        except AttributeError:
            pass

        if member.id == player.bot.user.id:
            """for b in self.bot.pool.get_all_bots():
                if b == player.bot:
                    if after.channel:
                        player._last_channel = after.channel
                    continue
                try:
                    try:
                        after.channel.voice_states[b.user.id]
                    except KeyError:
                        continue
                    if before.channel.permissions_for(member.guild.me).connect:
                        await asyncio.sleep(1)
                        await player.guild.voice_client.move_to(before.channel)
                    else:
                        player.set_command_log(text="O player foi finalizado porque me moveram ao canal "
                                                    f"{after.channel.mention} no qual o bot {b.user.mention} "
                                                    "também estava conectado gerando incompatibilidade com "
                                                    "meu sistema de multi-voice.", emoji="⚠️")
                        await player.destroy()
                    return
                except AttributeError:
                    pass
                except Exception:
                    traceback.print_exc()"""

            try:
                vc = member.guild.me.voice.channel
            except AttributeError:
                pass
            else:
                # tempfix para channel do voice_client não ser setado ao mover bot do canal.
                player.guild.voice_client.channel = vc
                player._last_channel = vc
                player.update = True

        try:
            check = [
                m
                for m in player.guild.me.voice.channel.members
                if not m.bot and not (m.voice.deaf or m.voice.self_deaf)
            ]
        except Exception:
            check = None

        if player.stage_title_event and member.bot and not player.is_closing:
            try:
                if isinstance(before.channel, disnake.StageChannel):
                    if before.channel.instance and member not in before.channel.members:
                        try:
                            await before.channel.instance.edit(topic="atualização automática desativada")
                        except Exception:
                            logger.exception("Falha em player_vc_disconnect")
                        player.stage_title_event = False

                else:
                    if isinstance(before.channel, disnake.VoiceChannel) and member not in before.channel.members:
                        await player.disable_voice_status(channel=before.channel)
            except Exception:
                logger.exception("Falha em player_vc_disconnect")

        if (
            member.bot
            and isinstance(after.channel, disnake.StageChannel)
            and after.channel.permissions_for(member).mute_members
        ):
            await asyncio.sleep(1.5)
            if member not in after.channel.speakers:
                try:
                    await member.guild.me.edit(suppress=False)
                except Exception:
                    logger.exception("Falha em player_vc_disconnect")

        if check:
            try:
                player.auto_skip_track_task.cancel()
            except AttributeError:
                pass
            player.auto_skip_track_task = None

        player.start_members_timeout(check=bool(check))

        if not member.guild.me.voice:
            await asyncio.sleep(1)
            if not player.is_closing and not player._new_node_task:
                try:
                    await player.destroy(force=True)
                except Exception:
                    logger.exception("Falha em player_vc_disconnect")

        # rich presence stuff

        if player.auto_pause:
            return

        if player.is_closing or (member.bot and not before.channel):
            return

        channels = set()

        try:
            channels.add(before.channel.id)
        except Exception:
            pass

        try:
            channels.add(after.channel.id)
        except Exception:
            pass

        try:
            try:
                vc = player.guild.me.voice.channel
            except AttributeError:
                vc = player.last_channel

            if vc.id not in channels:
                return
        except AttributeError:
            pass

        if not after or before.channel != after.channel:
            try:
                vc = player.guild.me.voice.channel
            except AttributeError:
                vc = before.channel

            if vc:
                try:
                    await player.process_rpc(
                        vc,
                        users=[member.id],
                        close=not player.guild.me.voice or after.channel != player.guild.me.voice.channel,
                        wait=True,
                    )
                except AttributeError:
                    logger.exception("Falha em player_vc_disconnect")
                    pass

                await player.process_rpc(vc, users=[m for m in vc.voice_states if (m != member.id)])

    async def check_available_bot(
        self, inter, guild: disnake.Guild, bot: BotCore = None, message: disnake.Message = None
    ):
        free_bots = []
        voice_channels = []
        bot_count = 0

        if bot:
            try:
                player = bot.music.players[guild.id]
            except KeyError:
                pass
            else:
                if player.guild.me.voice and inter.author.id in player.guild.me.voice.channel.voice_states:
                    return [bot]

        for b in self.bot.pool.get_all_bots():
            if not b.bot_ready:
                continue

            g = b.get_guild(guild.id)

            if not g:
                bot_count += 1
                continue

            author = g.get_member(inter.author.id)

            if not author:
                continue

            inter.author = author

            if b.user in inter.author.voice.channel.members:
                free_bots.append(b)
                break

            p: LavalinkPlayer = b.music.players.get(guild.id)

            if p:
                try:
                    vc = g.me.voice.channel
                except AttributeError:
                    vc = p.last_channel

                if not vc:
                    continue

                if inter.author.id in vc.members:
                    free_bots.append(b)
                    break
                else:
                    voice_channels.append(vc.mention)
                    continue

            free_bots.append(b)

        if not free_bots:
            if bot_count:
                txt = "**Todos os bots estão em uso no nomento...**"
                if voice_channels:
                    txt += "\n\n**Você pode conectar em um dos canais abaixo onde há sessões ativas:**\n" + ", ".join(
                        voice_channels
                    )
                    if inter.author.guild_permissions.manage_guild:
                        txt += "\n\n**Ou se preferir: Adicione mais bots de música no servidor atual clicando no botão abaixo:**"
                    else:
                        txt += (
                            "\n\n**Ou se preferir: Solicite a um administrador/manager do servidor para clicar no botão abaixo "
                            "para adicionar mais bots de música no servidor atual.**"
                        )
            else:
                txt = (
                    "**Não há bots de música compatíveis no servidor...**"
                    "\n\nSerá necessário adicionar pelo menos um bot compatível clicando no botão abaixo:"
                )

            kwargs = {}

            try:
                func = inter.edit_original_message
            except Exception:
                try:
                    func = inter.store_message.edit
                except Exception:
                    try:
                        func = message.edit
                    except Exception:
                        func = inter.send
                        kwargs["ephemeral"] = True

            await func(txt, components=[disnake.ui.Button(custom_id="bot_invite", label="Adicionar bots")], **kwargs)
            return []

        return free_bots

    async def reset_controller_db(
        self, guild_id: int, data: dict, inter: disnake.ApplicationCommandInteraction = None, *, bot=None
    ):
        data["player_controller"]["channel"] = None
        data["player_controller"]["message_id"] = None

        if bot is None and inter:
            try:
                bot = inter.music_bot
            except AttributeError:
                bot = inter.bot
        elif bot is None:
            bot = self.bot

        try:
            await bot.update_data(guild_id, data, db_name=DBModel.guilds)
        except Exception:
            logger.exception("Falha em reset_controller_db")

        try:
            player: LavalinkPlayer = bot.music.players[guild_id]
        except KeyError:
            return

        player.static = False

        if inter:
            try:
                if isinstance(inter.channel.parent, disnake.TextChannel):
                    player.text_channel = inter.channel.parent
                else:
                    player.text_channel = inter.channel
            except AttributeError:
                player.text_channel = inter.channel

    async def error_report_loop(self):
        while True:
            data = await self.error_report_queue.get()

            async with aiohttp.ClientSession() as session:
                webhook = disnake.Webhook.from_url(self.bot.config["AUTO_ERROR_REPORT_WEBHOOK"], session=session)
                await webhook.send(
                    username=self.bot.user.display_name, avatar_url=self.bot.user.display_avatar.url, **data
                )

            await asyncio.sleep(15)
