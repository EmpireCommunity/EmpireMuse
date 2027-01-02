"""Trazer o bot para a call de quem pediu uma música, sem ``Interaction``: qual bot, se ele pode entrar e onde ele escreve.

Os comandos criam o player com o ``inter`` antes de pedir (``Music.create_player``); por aqui passam o painel e a Activity.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any, Optional, Union

import disnake

from empiremuse.player.call import Call, away_code, bot_channel, read_guild_data, voice_channel
from empiremuse.player.results import Actor, Refused
from empiremuse.utils.music.errors import GenericError

STAGE_JOIN_TRIES = 5
STAGE_JOIN_WAIT_S = 1
JOIN_GRACE_S = 10  # até a entrada na call aparecer no cache do bot


def _may_write(channel: Any, me: Any) -> bool:
    perms = channel.permissions_for(me)
    return bool(perms.view_channel and perms.send_messages and perms.embed_links)


def text_channel_for(bot: Any, guild: Any, voice: Any, guild_data: dict) -> Any:
    """Onde o player escreve: o canal da Jukebox, senão o chat da própria call, senão ``None``."""
    static_id = guild_data["player_controller"]["channel"]
    for channel in (bot.get_channel(int(static_id)) if static_id else None, voice):
        if channel is not None and _may_write(channel, guild.me):
            return channel
    return None


def join_refusal(bot: Any, guild: Any, voice: Any, guild_data: dict) -> Optional[Refused]:
    """Por que o bot não pode entrar nesta call (os motivos do ``can_connect``), ou ``None``."""
    from empiremuse.utils.music.checks import check_channel_limit

    perms = voice.permissions_for(guild.me)
    if not perms.connect or not (perms.speak or isinstance(voice, disnake.StageChannel)):
        return Refused("no_voice_permission")
    if not check_channel_limit(guild.me, voice):
        return Refused("call_full")
    ours = any(b is not bot and b.user and b.user.id in voice.voice_states for b in bot.pool.get_all_bots())
    if ours or (guild_data["check_other_bots_in_vc"] and any(m.bot and m.id != guild.me.id for m in voice.members)):
        return Refused("other_bot")
    return None


async def bring_player(
    pool: Any,
    actor: Actor,
    guild_id: int,
    *,
    checked: bool,
    voice_only: bool = False,
    now: float,
    mark: Callable[..., None],
    ready: Optional[Callable[[Any, Any], Awaitable[Any]]] = None,
) -> Union[Call, Refused]:
    """O player que vai entrar na call de ``actor``: o do bot que ele já escolheu ou o do primeiro livre, criado aqui se não existe.
    Chamado com a vaga de criação do servidor. ``checked``: quem chama confere sozinho se o bot pode entrar.
    ``mark(player)``: este pedido conta com o player, dito antes de qualquer espera; ``made``: criado por ele, dito já no registro. ``ready(bot, call)``: o que falta conferir antes de criar o player; devolve o nó dele (sem isso, o melhor nó).
    Um player que perdeu a call não recebe pedido (núcleo 2): só conta como entrando o que acabou de conectar na mesma call."""
    from empiremuse.utils.music.checks import is_radio_only, pick_request_bot

    seen = [b for b in pool.get_all_bots() if b.user and voice_channel(b, guild_id, actor.user_id) is not None]
    if not seen:
        return Refused(away_code(pool, actor.guild_id if actor.bot_id is None else None))
    bot = next((b for b in seen if b.user.id == actor.bot_id), None)
    if bot is None:
        bot = pick_request_bot(pool, guild_id, seen[0].get_guild(guild_id).get_member(actor.user_id))
    # a pessoa e a call lidas de novo, agora do bot que vai tocar
    voice = voice_channel(bot, guild_id, actor.user_id) if bot is not None else None
    if voice is None:
        return Refused("no_free_bot")
    if voice_only and not isinstance(voice, disnake.VoiceChannel):
        return Refused("not_in_voice")
    if not bot.gateway_up(guild_id):
        return Refused("bot_unavailable")
    guild, player = bot.get_guild(guild_id), bot.music.players.get(guild_id)
    if player is not None and (player.is_closing or getattr(player, "radio_id", None) is not None):
        return Refused("no_free_bot")
    if player is not None:
        mark(player)
    if player is not None and player.is_connected:
        if (
            getattr(bot_channel(bot, guild_id), "id", voice.id) != voice.id
        ):  # a pessoa trocou de call; o bot continua na dele
            return Refused("other_call" if bot.user.id == actor.bot_id else "no_free_bot")
        if player.joined_at is None or now - player.joined_at >= JOIN_GRACE_S:
            return Refused("no_player", {"reason": "reconnecting"})
        if int(player.channel_id) != voice.id:
            return Refused("no_free_bot")  # já está entrando em outra call
        return Call(bot, guild_id, player, voice.id, joining=True)
    if not checked:
        if is_radio_only(bot) or (player is None and bot_channel(bot, guild_id) is not None):
            return Refused("no_free_bot")
        try:
            guild_data = await read_guild_data(bot, guild_id)
        except TimeoutError:
            return Refused("bot_unavailable")
        if refused := join_refusal(bot, guild, voice, guild_data):
            return refused
        if player is None:
            if (text := text_channel_for(bot, guild, voice, guild_data)) is None:
                return Refused("no_text_channel")
            cog = bot.get_cog("Music")
            try:
                node = await (ready(bot, voice) if ready is not None else cog.get_best_node(bot))
            except GenericError:
                return Refused("node_unavailable")
            if (member := guild.get_member(actor.user_id)) is None or member.voice is None:
                return Refused("not_in_voice")  # saiu durante as leituras
            made = partial(mark, made=True)
            player = await cog.build_player(member, bot, guild, text, guild_data=guild_data, node=node, on_created=made)
            mark(player)
    if player is None:
        return Refused("no_player")
    return Call(bot, guild_id, player, voice.id, joining=True)


async def join(player: Any, connecting: Awaitable[Any], now: float) -> None:
    """Entra na call. Uma entrada que falhou não deixa o player como conectado: o próximo pedido tenta de novo."""
    player.joined_at = now
    try:
        await connecting
    except BaseException:
        if bot_channel(player.bot, player.guild_id) is None:
            player.channel_id = player.joined_at = None
        raise


async def join_voice(player: Any, voice: Any) -> None:
    """Conecta o player; no palco, espera a entrada e assume o lugar de orador quando pode."""
    await player.connect(voice.id, self_deaf=True)
    if not isinstance(voice, disnake.StageChannel):
        return
    me = player.guild.me
    if not voice.permissions_for(me).mute_members:
        return
    for _ in range(STAGE_JOIN_TRIES):
        await asyncio.sleep(STAGE_JOIN_WAIT_S)
        if player.guild.me.voice:
            await player.guild.me.edit(suppress=False)
            return
