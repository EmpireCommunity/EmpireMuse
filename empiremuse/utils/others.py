# -*- coding: utf-8 -*-
from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import logging
import re
from inspect import iscoroutinefunction
from io import BytesIO
from typing import TYPE_CHECKING, Any, Union, Optional

import disnake
from disnake.ext import commands

from empiremuse.rules.apoiador import support_link
from empiremuse.rules.i18n import fit
from empiremuse.utils.db import DBModel
from empiremuse.utils.music.app_emojis import APP_EMOJIS
from empiremuse.utils.music.app_emojis import emoji as app_emoji
from empiremuse.utils.music.converters import md_link
from empiremuse.utils.music.errors import GenericError, ArgumentParsingError
from empiremuse.utils.music import v2
from empiremuse.utils.music.guild_pin import load_guild_pin

if TYPE_CHECKING:
    from empiremuse.utils.client import BotCore
    from empiremuse.utils.music.models import LavalinkPlayer


logger = logging.getLogger(__name__)


class Test:
    def is_done(self):
        return False


class CommandArgparse(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs.pop("exit_on_error", None)
        kwargs.pop("allow_abbrev", None)
        kwargs.pop("add_help", None)

        try:
            super().__init__(*args, exit_on_error=False, allow_abbrev=False, add_help=False, **kwargs)
        except TypeError:
            super().__init__(*args, allow_abbrev=False, add_help=False, **kwargs)

    def parse_known_args(self, args=None, namespace=None):
        try:
            return super().parse_known_args(args, namespace)
        except argparse.ArgumentError as e:
            if "ignored explicit argument" not in str(e):
                raise e

            for arg_name in e.argument_name.split("/"):
                for c, a in enumerate(args):
                    if a.startswith(arg_name):
                        args[c] = a.replace("-", "", 1)
                        return self.parse_known_args(args, namespace)

    def error(self, message: str):
        raise ArgumentParsingError(message)


class CustomContext(commands.Context):
    bot: BotCore

    def __init__(self, prefix, view, bot: BotCore, message):
        super(CustomContext, self).__init__(prefix=prefix, view=view, bot=bot, message=message)
        self.response = Test()
        self.response.defer = self.defer
        self.user = self.author
        self.guild_id = self.guild.id
        self.channel_id = self.channel.id
        self.store_message = None
        self.sent_messages = []
        self.command_failed = False
        self.application_command = None

    async def defer(self, ephemeral: bool = False, *args, **kwargs):
        if ephemeral:
            return

        if self.bot.config["ENABLE_DEFER_TYPING"]:
            await self.trigger_typing()
        else:
            perms = self.channel.permissions_for(self.guild.me)
            if self.message.author.id != self.bot.user.id and perms.send_messages and perms.add_reactions:
                await self.message.add_reaction("⌛")
        return

    async def send(self, content: Optional[str] = None, **kwargs):
        try:
            kwargs.pop("ephemeral")
        except Exception:
            pass

        try:
            kwargs.pop("fail_if_not_exists")
        except Exception:
            pass

        try:
            if not kwargs["view"]:
                del kwargs["view"]
        except KeyError:
            pass

        # if self.channel.permissions_for(self.guild.me).read_message_history:
        #    return await super().reply(fail_if_not_exists=False, content=content, **kwargs)

        msg = await super().send(content=content, **kwargs)
        if msg is not None:
            self.sent_messages.append(msg)
        return msg

    async def reply(self, content: Optional[str] = None, **kwargs):
        try:
            kwargs.pop("ephemeral")
        except Exception:
            pass
        try:
            kwargs.pop("fail_if_not_exists")
        except Exception:
            pass

        try:
            if not kwargs["view"]:
                del kwargs["view"]
        except KeyError:
            pass

        if not self.channel.permissions_for(self.guild.me).read_message_history:
            if self.author.mention not in content:
                content = f"{self.author.mention}. {content}"

            msg = await super().send(content=content, **kwargs)
            if msg is not None:
                self.sent_messages.append(msg)
            return msg

        if self.author.id == self.bot.user.id and self.author.mention not in content:
            content = f"{self.author.mention}. {content}"

        msg = await super().reply(fail_if_not_exists=False, content=content, **kwargs)
        if msg is not None:
            self.sent_messages.append(msg)
        return msg


class PoolCommand(commands.Command):
    def __init__(self, func, **kwargs):
        super().__init__(func, **kwargs)
        self.pool_return_first = kwargs.pop("return_first", False)
        self.pool_check_player = kwargs.pop("check_player", True)
        self.pool_only_voiced = kwargs.pop("only_voiced", False)


class ProgressBar:
    def __init__(self, position: Union[int, float], total: Union[int, float], bar_count: int = 10):
        self.start = int(bar_count * (position / total))
        self.end = int(bar_count - self.start) - 1


class PlayerControls:
    add_song = "musicplayer_add_song"
    enqueue_fav = "musicplayer_enqueue_fav"
    play = "musicplayer_play"
    stop = "musicplayer_stop"
    pause_resume = "musicplayer_playpause"
    pause = "musicplayer_pause"
    resume = "musicplayer_resume"
    back = "musicplayer_back"
    skip = "musicplayer_skip"
    volume = "musicplayer_volume"
    shuffle = "musicplayer_shuffle"
    seek_to_start = "musicplayer_seek_to_start"
    readd = "musicplayer_readd_songs"
    loop_mode = "musicplayer_loop_mode"
    queue = "musicplayer_queue"
    nightcore = "musicplayer_nightcore"
    help_button = "musicplayer_help"
    restrict_mode = "musicplayer_restrict_mode"
    miniqueue = "musicplayer_miniqueue"
    jukebox_thread = "musicplayer_jukebox_thread"
    fav_manager = "musicplayer_fav_manager"
    autoplay = "musicplayer_autoplay"
    add_favorite = "musicplayer_add_favorite"
    set_voice_status = "musicplayer_set_voice_status"
    lyrics = "musicplayer_lyrics"
    embed_add_fav = "musicplayer_embed_add_fav"
    embed_enqueue_track = "musicplayer_embed_enqueue_track"
    embed_enqueue_playlist = "musicplayer_embed_enqueue_playlist"
    embed_forceplay = "musicplayer_embed_forceplay"
    lastfm_scrobble = "musicplayer_lastfm_scrobble"


class EmbedPaginator(disnake.ui.View):
    def __init__(
        self, ctx: Union[CustomContext, disnake.MessageInteraction], embeds: list[disnake.Embed], *, timeout=180
    ):
        super().__init__(timeout=timeout)
        bot = getattr(ctx, "bot", None)
        # o Unicode dos decoradores é a reserva; o emoji do bot que envia vale quando existe
        self.back.emoji = app_emoji(bot, "arrow_left")
        self.next.emoji = app_emoji(bot, "arrow_right")
        self.close.emoji = app_emoji(bot, "stop")
        self.ctx = ctx
        self.embeds = embeds
        self.current = 0
        self.max_page = len(embeds) - 1
        self.message: Optional[disnake.Message] = None

    async def interaction_check(self, interaction: disnake.MessageInteraction) -> bool:
        if interaction.author != self.ctx.author:
            await interaction.send(
                f"Apenas o membro {self.ctx.author.mention} pode usar os botões dessa mensagem...", ephemeral=True
            )
            return False

        return True

    @disnake.ui.button(emoji="⬅️", style=disnake.ButtonStyle.grey)
    async def back(self, button, interaction: disnake.MessageInteraction):
        if self.current == 0:
            self.current = self.max_page
        else:
            self.current -= 1
        await interaction.response.edit_message(embed=self.embeds[self.current])

    @disnake.ui.button(emoji="➡️", style=disnake.ButtonStyle.grey)
    async def next(self, button, interaction: disnake.MessageInteraction):
        if self.current == self.max_page:
            self.current = 0
        else:
            self.current += 1
        await interaction.response.edit_message(embed=self.embeds[self.current])

    @disnake.ui.button(emoji="⏹️", style=disnake.ButtonStyle.red, label="Fechar")
    async def close(self, button, interaction: disnake.MessageInteraction):
        await interaction.message.delete()
        self.stop()

    async def on_timeout(self):
        try:
            await self.message.delete()
        except Exception:
            pass

        self.stop()


def jukebox_buttons(bot: BotCore, tr) -> list[disnake.ui.Button]:
    """O botão de pedir música; ``tr`` é o tradutor do servidor (``await bot.pool.i18n.for_guild(guild)``)."""
    return [
        disnake.ui.Button(
            label=fit(tr("player.request_a_song"), 80),
            emoji=app_emoji(bot, "music_notes"),
            custom_id=PlayerControls.add_song,
        ),
    ]


def pool_command(*args, **kwargs) -> PoolCommand:
    return commands.command(*args, **kwargs, cls=PoolCommand)


def chunk_list(lst: list, amount: int):
    return [lst[i : i + amount] for i in range(0, len(lst), amount)]


async def check_cmd(cmd, inter: Union[disnake.Interaction, disnake.ModalInteraction, CustomContext]):
    """try:
        inter.application_command = cmd
        await cmd._max_concurrency.acquire(inter)
    except AttributeError:
        pass"""

    if isinstance(inter, CustomContext):
        await cmd.can_run(inter)

    else:
        for command_check in cmd.checks:
            c = (await command_check(inter)) if iscoroutinefunction(command_check) else command_check(inter)
            if not c:
                raise commands.CheckFailure()

    if cmd._buckets._cooldown:
        bucket = cmd._buckets.get_bucket(inter)  # type: ignore
        if bucket:
            retry_after = bucket.update_rate_limit()
            if retry_after:
                raise commands.CommandOnCooldown(cooldown=bucket, retry_after=retry_after, type=cmd._buckets.type)

    """try:
        chkcmd = list(cmd.children.values())[0]
    except (AttributeError, IndexError):
        try:
            chkcmd = inter.bot.get_slash_command(cmd.qualified_name.split()[-2])
        except IndexError:
            chkcmd = None

    if chkcmd:
        await check_cmd(chkcmd, inter)"""


async def send_message(
    inter: Union[disnake.Interaction, disnake.ApplicationCommandInteraction],
    text=None,
    **kwargs,
):
    # correção temporária usando variavel kwargs.

    try:
        bot = inter.music_bot
    except AttributeError:
        bot = inter.bot

    try:
        if not kwargs["components"]:
            kwargs["components"] = []
    except KeyError:
        pass

    try:
        if not kwargs["view"]:
            del kwargs["view"]
    except KeyError:
        pass

    if hasattr(inter, "self_mod"):
        if inter.response.is_done():
            await inter.edit_original_message(content=text, **kwargs)
        else:
            await inter.response.edit_message(content=text, **kwargs)

    else:
        try:
            try:
                channel = inter.music_bot.get_channel(inter.channel_id)
            except AttributeError:
                channel = inter.channel

            is_forum = False

            try:
                if isinstance(channel.parent, disnake.ForumChannel):
                    is_forum = True
            except AttributeError:
                pass

            if is_forum:
                thread_kw = {}
                if channel.locked and channel.guild.me.guild_permissions.manage_threads:
                    thread_kw.update({"locked": False, "archived": False})
                elif channel.archived and channel.owner_id == bot.user.id:
                    thread_kw["archived"] = False
                if thread_kw:
                    await channel.edit(**thread_kw)

        except AttributeError:
            pass
        try:
            if inter.response.is_done() and isinstance(inter, disnake.ApplicationCommandInteraction):
                await inter.edit_original_message(content=text, **kwargs)
            else:
                await inter.send(text, ephemeral=True, **kwargs)
        except disnake.InteractionTimedOut, disnake.HTTPException:
            try:
                if isinstance(inter.channel, disnake.Thread):
                    send_message_perm = inter.channel.parent.permissions_for(inter.guild.me).send_messages_in_threads
                else:
                    send_message_perm = inter.channel.permissions_for(inter.guild.me).send_messages

                if not send_message_perm:
                    return
            except AttributeError:
                return
            await inter.channel.send(text, **kwargs)


async def send_idle_embed(
    target: Union[disnake.Message, disnake.TextChannel, disnake.Thread, disnake.MessageInteraction],
    text="",
    *,
    bot: BotCore,
    force=False,
    guild_data: dict = None,
    as_v2: Optional[bool] = None,
):
    """``as_v2=False`` força o ocioso V1 (a troca V2 para V1 de um player); ``None`` decide pela mensagem e pela skin gravada."""
    if not target:
        return

    try:
        is_forum = isinstance(target.channel.parent, disnake.ForumChannel)
    except AttributeError:
        is_forum = False

    try:
        guild_id = target.guild_id
    except AttributeError:
        guild_id = target.guild.id

    if not guild_data:
        guild_data = await bot.get_data(guild_id, db_name=DBModel.guilds)

    tr = await bot.pool.i18n.for_guild(target.guild)

    try:
        cmd = (
            f"</play:"
            + str(bot.get_global_command_named("play", cmd_type=disnake.ApplicationCommandType.chat_input).id)
            + ">"
        )
    except AttributeError:
        cmd = "/play"

    providers = set()

    for n in bot.music.nodes.values():
        try:
            for p in n.info["sourceManagers"]:
                if p == "youtube":
                    if "ytsearch" not in n.original_providers and "ytmsearch" not in n.original_providers:
                        continue
                elif p == "http":
                    continue
                providers.add(p)
        except Exception:
            continue

    links = (
        f"{md_link('Youtube', 'https://www.youtube.com/')}, {md_link('Soundcloud', 'https://soundcloud.com/')}, "
        f"{md_link('Spotify', 'https://open.spotify.com/')}, {md_link('Twitch', 'https://www.twitch.tv/')}"
    )
    embed = disnake.Embed(
        description=fit(
            tr("player.idle.request_in_post" if is_forum else "player.idle.request_in_channel", cmd=cmd, links=links),
            4096,
        ),
        color=bot.get_color(target.guild.me),
    )

    if text:
        embed.description += tr("player.idle.last_action", text=text.replace("**", ""))

    embed.set_thumbnail(target.guild.me.display_avatar.replace(size=256).url)

    components = []

    select = await load_guild_pin(bot, tr, guild_id, placeholder_key="player.idle.server_songs_placeholder")
    if select is not None:
        components.append(select)

    components.extend(jukebox_buttons(bot, tr))

    if is_forum:
        content = tr("player.idle.request_forum_content")
    else:
        content = None

    if as_v2 is not False and await _idle_in_v2(bot, guild_id, guild_data, target):
        # a Jukebox V2: o ocioso também é V2 (spec §4), sem o texto antigo e sem "última ação"; sem player não há timer de desligar
        from empiremuse.utils.music.skins.muse import muse_jukebox

        body = muse_jukebox.idle_payload(tr, components, lead=content or "")
    else:
        body = {"embed": embed, "components": components, "content": content, "attachments": []}
    send_body = {name: value for name, value in body.items() if name != "attachments"}

    if isinstance(target, disnake.MessageInteraction):
        await v2.edit_from_interaction(target, where="send_idle_embed", expected=True, **body)
        message = target.message

    elif isinstance(target, disnake.Message):
        if guild_data["player_controller"]["channel"] != str(target.channel.id) and not force:
            return target

        if target.author == target.guild.me:
            # attachments=[]: um anexo de player que estava nesta mensagem sai junto
            await v2.edit_message(target, where="send_idle_embed", expected=True, **body)
            message = target
        else:
            message = await target.channel.send(**send_body)
    else:
        channel = bot.get_channel(target.id)

        if isinstance(channel, disnake.Thread) and guild_data["player_controller"]["channel"] == str(channel.id):
            if is_forum:
                func = channel.fetch_message
            else:
                func = channel.parent.fetch_message
            try:
                message = await func(channel.id)
            except disnake.NotFound:
                message = None
                if isinstance(channel.parent, disnake.ForumChannel):
                    thread = None

                    for t in channel.parent.threads:
                        if t.owner_id == bot.user.id:
                            try:
                                message = await t.fetch_message(t.id)
                            except disnake.NotFound:
                                continue
                            thread = t
                            thread_kw = {}
                            if thread.locked and target.permissions_for(target.guild.me).manage_threads:
                                thread_kw.update({"locked": False, "archived": False})
                            elif thread.archived:
                                thread_kw["archived"] = False
                            if thread_kw:
                                await thread.edit(**thread_kw)
                            break

                    if not thread and target.guild.me.guild_permissions.read_message_history:
                        async for t in target.parent.archived_threads(limit=100):
                            if t.owner_id == bot.user.id:
                                try:
                                    message = await t.fetch_message(t.id)
                                except disnake.NotFound:
                                    continue
                                thread_kw = {}
                                if thread.locked and target.permissions_for(target.guild.me).manage_threads:
                                    thread_kw.update({"locked": False, "archived": False})
                                elif thread.archived:
                                    thread_kw["archived"] = False
                                if thread_kw:
                                    await thread.edit(**thread_kw)
                                break
            else:
                # ``attachments=[]``: o anexo do player sai junto (o embed ocioso não tem anexo)
                await v2.edit_message(message, where="send_idle_embed", expected=True, **body)
        else:
            message = await channel.send(**send_body)

    if (
        isinstance(message.channel, (disnake.Thread, disnake.TextChannel))
        and not message.pinned
        and not is_forum
        and message.channel.permissions_for(target.guild.me).pin_messages
    ):
        await pin_quietly(message, reason="Player controller")

    return message


PIN_NOTICE_SCAN = 8  # as mensagens mais recentes do canal (de novas para velhas): o aviso é a última coisa postada


async def pin_quietly(message: disnake.Message, *, reason: str) -> None:
    """Fixa a mensagem e apaga o aviso de sistema "fixou uma mensagem" que o Discord posta no canal (a troca de player
    V1/V2 cria uma mensagem nova e, sem isto, deixava um aviso por troca). Sem ``Manage Messages`` o aviso fica."""
    await message.pin(reason=reason)
    channel = message.channel
    me = message.guild.me
    perms = channel.permissions_for(me)
    if not (perms.manage_messages and perms.read_message_history):
        return
    try:
        async for item in channel.history(limit=PIN_NOTICE_SCAN):
            reference = getattr(item, "reference", None)
            if (
                item.type is disnake.MessageType.pins_add
                and item.author.id == me.id
                and getattr(reference, "message_id", None) == message.id
            ):
                await item.delete()
                return
    except disnake.HTTPException:
        logger.debug("Aviso de fixação não apagado", exc_info=True)


async def _idle_in_v2(bot: BotCore, guild_id: int, guild_data: dict, target: Any) -> bool:
    """O ocioso do canal da Jukebox sai em V2 se a mensagem já é V2 ou se a skin do canal é a Jukebox V2."""
    message = target if isinstance(target, disnake.Message) else getattr(target, "message", None)
    if message is not None and v2.is_v2(message):
        return True
    from empiremuse.rules.skins import DEFAULT_JUKEBOX_SKIN, resolve_skin_alias, saved_player_skins

    try:
        global_data = await bot.get_global_data(guild_id, db_name=DBModel.guilds)
        static = saved_player_skins(guild_data["player_controller"], global_data)[1]
    except KeyError, TypeError:
        static = None
    effective = static or bot.pool.default_static_skin or DEFAULT_JUKEBOX_SKIN
    return resolve_skin_alias(effective) == "muse_jukebox"  # um padrão com id antigo desenha a C, e o ocioso também


def string_to_file(txt, filename="result.txt"):
    if isinstance(txt, dict):
        txt = json.dumps(txt, indent=4, ensure_ascii=False)
    return disnake.File(fp=BytesIO(txt.encode("utf-8")), filename=filename or "result.txt")


async def fav_list(inter, query: str):
    data = await inter.bot.get_global_data(inter.author.id, db_name=DBModel.users)

    lst = sorted(
        [
            f"> itg: {integrationname}"
            for integrationname in data["integration_links"]
            if not query or query.lower() in integrationname.lower()
        ]
    )

    if len(lst) > 20:
        return lst

    lst.extend(
        sorted([f"> fav: {favname}" for favname in data["fav_links"] if not query or query.lower() in favname.lower()])
    )

    return lst[:20]


async def pin_list(inter, query: str, *, prefix=""):
    return sorted(
        [
            f"{prefix}{pinname}"
            for pinname in (await inter.bot.get_data(inter.guild.id, db_name=DBModel.guilds))["player_controller"][
                "fav_links"
            ]
            if not query or query.lower() in pinname.lower()
        ][:20]
    )


def paginator(txt: str, max_size=1910):
    pages = commands.Paginator(prefix=None, suffix=None)
    pages.max_size = max_size
    for line in txt.splitlines():
        if len(line) >= pages.max_size - 3:
            l = [(line[i : i + pages.max_size - 3]) for i in range(0, len(line), pages.max_size - 3)]
            for l2 in l:
                pages.add_line(l2)
        else:
            pages.add_line(line)
    pages.close_page()
    return pages.pages


yt_url_regex = re.compile(r"^(https?://)?(www\.)?(youtube\.com|youtu\.be)/.+")
sc_url_regex = re.compile(r"^(https?://)?(www\.)?(soundcloud\.com)/.+")
dz_url_regex = re.compile(
    r"(https?://)?(www\.)?deezer\.com/(?P<countrycode>[a-zA-Z]{2}/)?(?P<type>track|album|playlist|artist|profile)/(?P<identifier>[0-9]+)"
)
sp_url_regex = re.compile(r"^(https?://)?(www\.)?(open\.spotify\.com|spotify\.com)/.+")
tw_url_regex = re.compile(r"^(https?://)?(www\.)?(twitch\.tv)/([A-Za-z0-9_]{4,25})(/.+)?")
am_url_regex = re.compile(
    r"(https?://)?(www\.)?music\.apple\.com/((?P<countrycode>[a-zA-Z]{2})/)?(?P<type>album|playlist|artist|song)(/[\w-]+)?/(?P<identifier>[a-zA-Z\d\-.]+)(\?i=(?P<identifier2>\d+))?"
)
js_url_regex = re.compile(r"(https?://)(www\.)?jiosaavn\.com/(song|album|featured|artist)/([a-zA-Z0-9-_]+)")

# nome da fonte (como o resto do código a chama) -> nome do emoji em ``APP_EMOJIS``
_SOURCE_EMOJI_NAMES = {
    "youtube": "youtube",
    "soundcloud": "soundcloud",
    "spotify": "spotify",
    "deezer": "deezer",
    "applemusic": "applemusic",
    "twitch": "twitch",
    "jiosaavn": "jiosaavn",
    "tidal": "tidal",
    "youtubemusic": "youtube_music",
    "last.fm": "lastfm",
    "bandcamp": "bandcamp",
}
music_source_emoji_data = {source: APP_EMOJIS[name] for source, name in _SOURCE_EMOJI_NAMES.items()}


def music_source_emoji(name: str, bot: BotCore | None = None):
    """Emoji da fonte: ``emojis.json`` do dono, emoji de aplicação de ``bot`` ou Unicode (sem ``bot``, só a reserva)."""
    return app_emoji(bot, _SOURCE_EMOJI_NAMES.get(name, "play_source"))


def get_source_emoji_cfg(bot: BotCore, url: str):
    if yt_url_regex.match(url):
        source = "youtube"
    elif sc_url_regex.match(url):
        source = "soundcloud"
    elif sp_url_regex.match(url):
        source = "spotify"
    elif dz_url_regex.match(url):
        source = "deezer"
    elif tw_url_regex.match(url):
        source = "twitch"
    elif am_url_regex.match(url):
        source = "applemusic"
    elif js_url_regex.match(url):
        source = "jiosaavn"
    elif url.startswith(("https://listen.tidal.com/", "http://www.tidal.com/")):
        source = "tidal"
    else:
        return None

    try:
        return bot.pool.emoji_data["music_sources"][source]
    except Exception:
        pass

    name = _SOURCE_EMOJI_NAMES[source]
    value = app_emoji(bot, name)

    return value if value != APP_EMOJIS[name] else None


def music_source_emoji_url(url: str, bot: BotCore | None = None):
    if yt_url_regex.match(url):
        return app_emoji(bot, "youtube"), "youtube"

    if sc_url_regex.match(url):
        return app_emoji(bot, "soundcloud"), "soundcloud"

    if dz_url_regex.match(url):
        return app_emoji(bot, "deezer"), "deezer"

    if sp_url_regex.match(url):
        return app_emoji(bot, "spotify"), "spotify"

    if tw_url_regex.match(url):
        return app_emoji(bot, "twitch"), "twitch"

    if am_url_regex.match(url):
        return app_emoji(bot, "applemusic"), "applemusic"

    if url == ">> saved_queue <<":
        return "💾", ""

    return app_emoji(bot, "play_source"), "Plat. Desconhecida"


def music_source_emoji_id(id_: str, bot: BotCore | None = None):
    id_ = id_.replace("> itg: ", "").replace("> fav: ", "").replace("> svq: ", "").split()[0]

    if id_ == "【YT】:":
        return app_emoji(bot, "youtube")

    if id_ == "【SC】:":
        return app_emoji(bot, "soundcloud")

    if id_ == "【SP】:":
        return app_emoji(bot, "spotify")

    if id_ == "【DZ】:":
        return app_emoji(bot, "deezer")

    return app_emoji(bot, "play_source")


async def select_bot_pool(
    inter: Union[CustomContext, disnake.MessageInteraction, disnake.ApplicationCommandInteraction],
    first=False,
    return_new=False,
    edit_original=False,
):
    if isinstance(inter, CustomContext):
        if len(inter.bot.pool.get_all_bots()) < 2:
            return inter, inter.bot

    bots = {}

    for pb in inter.bot.pool.get_all_bots():
        if pb.appinfo and pb.get_guild(inter.guild_id):
            bots[pb.user.id] = pb

    if not bots:
        try:
            allow_private = inter.application_command.extras["allow_private"]
        except Exception:
            allow_private = False

        if allow_private:
            return inter, inter.bot

        if bcount := len([b for b in inter.bot.pool.get_all_bots() if b.appinfo and b.appinfo.bot_public]):
            raise GenericError(
                f"**Será necessário adicionar no servidor pelo menos um bot compatível clicando no botão abaixo:**",
                components=[disnake.ui.Button(custom_id="bot_invite", label=f"Adicionar bot{'s'[: bcount ^ 1]}")],
            )
        else:
            raise GenericError("**Não há bots compatíveis com meus comandos no servidor...**")

    if len(bots) == 1 or first:
        return inter, list(bots.values())[0]
    else:
        opts = [disnake.SelectOption(label=f"{b.user}", value=f"{b.user.id}", emoji="🎶") for b in bots.values()]

        opts.append(disnake.SelectOption(label="Cancelar", value="cancel", emoji="❌"))

        try:
            add_id = f"_{inter.id}"
        except AttributeError:
            add_id = ""

        embed = disnake.Embed(
            color=inter.bot.get_color(),
            description="**Selecione um bot abaixo:**\n"
            f"Nota: você tem apenas <t:{int((disnake.utils.utcnow() + datetime.timedelta(seconds=45)).timestamp())}:R> para escolher!",
        )

        components = [disnake.ui.Select(custom_id=f"select_bot{add_id}", options=opts)]

        if edit_original:
            msg = await inter.response.edit_message(embed=embed, components=components)
        else:
            msg = await inter.send(inter.author.mention, embed=embed, ephemeral=True, components=components)

        def check_bot_selection(i: Union[CustomContext, disnake.MessageInteraction]):
            try:
                return i.data.custom_id == f"select_bot_{inter.id}" and i.author == inter.author
            except AttributeError:
                return i.author == inter.author and i.message.id == msg.id

        try:
            new_inter: disnake.MessageInteraction = await inter.bot.wait_for(
                "dropdown", timeout=45, check=check_bot_selection
            )
        except asyncio.TimeoutError:
            try:
                await msg.edit(conent="Tempo de seleção esgotado!", embed=None, view=None)
            except Exception:
                pass
            return None, None

        update_inter(inter, new_inter)

        try:
            func = inter.response.edit_message
        except AttributeError:
            func = msg.edit

        if new_inter.data.values[0] == "cancel":
            await func(
                embed=disnake.Embed(description="**Seleção cancelada!**", color=inter.bot.get_color()), components=None
            )
            return None, None

        if return_new:
            inter = new_inter

        if msg:
            inter.store_message = msg

        try:
            return inter, bots[int(new_inter.data.values[0])]
        except KeyError:
            raise GenericError("**O bot selecionado foi removido do servidor antes de sua seleção...**")


def queue_track_index(
    inter: disnake.ApplicationCommandInteraction,
    bot: BotCore,
    query: str,
    match_count: int = 1,
    case_sensitive: bool = False,
):
    player: LavalinkPlayer = bot.music.players[inter.guild_id]

    try:
        query, unique_id = query.split(" || ID > ")
    except Exception:
        unique_id = None

    query_split = query.lower().split()

    tracklist = []

    count = int(match_count)

    for counter, track in enumerate(player.queue + player.queue_autoplay):
        if unique_id is not None:
            if unique_id == track.unique_id:
                return [
                    (
                        counter,
                        track,
                    )
                ]

            if match_count < 2:
                continue

        if case_sensitive:
            track_split = track.title.lower().split()

            try:
                check = all(w == track_split[i] for i, w in enumerate(query_split))
            except IndexError:
                continue

            if check:
                tracklist.append(
                    (
                        counter,
                        track,
                    )
                )
                count -= 1
                if not count:
                    break

        else:
            track_title = track.title.lower().split()

            q_found = 0

            for q in query_split:
                for t in track_title:
                    if q in t:
                        q_found += 1
                        track_title.remove(t)
                        break

            if q_found == len(query_split):
                tracklist.append(
                    (
                        counter,
                        track,
                    )
                )
                count -= 1
                if not count:
                    break

    return tracklist


async def report_problem_buttons(bot: Any, guild: Any) -> list[disnake.ui.Button]:
    """O botão de ``REPORT_PROBLEM_URL``; nenhum se ele está vazio ou não é um ``https://`` limpo."""
    url = (bot.config.get("REPORT_PROBLEM_URL") or "").strip()
    if not support_link(
        url.partition("#")[0]
    ):  # a conferência de links não aceita ``#``, e o padrão aponta para uma seção
        return []
    tr = await bot.pool.i18n.for_guild(guild)
    return [disnake.ui.Button(label=tr("legacy.error.report_problem"), url=url, emoji="🚩")]


def update_inter(old: Union[disnake.Interaction, CustomContext], new: disnake.Interaction):
    if not new:
        return

    if isinstance(old, CustomContext):
        old.inter = new
    else:
        old.token = new.token
        old.id = new.id

        try:
            old.response = new.response
        except AttributeError:
            pass

        try:
            old.self_mod = True
        except AttributeError:
            pass
