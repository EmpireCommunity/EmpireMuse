"""Entrada ociosa na call: ao abrir a Activity e, se ela abriu antes, quando a pessoa entra numa call.

Cada pedido tenta uma vez só. Quem parou o player ou tirou o bot da call é respeitado: nada aqui volta sozinho, só com uma abertura ou
uma entrada em call novas. Toda recusa vai ao log com o código fixo, sem dizer de quem.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

import disnake

from empiremuse.player.bring import bring_player, join, join_refusal, join_voice
from empiremuse.player.call import bot_channel, look, read_guild_data, voice_channel
from empiremuse.player.preparing import is_idle
from empiremuse.player.results import Actor, Refused
from empiremuse.utils.guild_ban import bans_of

if TYPE_CHECKING:
    from empiremuse.player.service import PlayerControlService

logger = logging.getLogger(__name__)

SEEN_WAIT_S = 1.0  # até a entrada da pessoa chegar a todos os bots: o que vai tocar pode ser o último a vê-la


def _refusal(service: PlayerControlService, guild_id: int, user_id: int, player: Any = None) -> Optional[str]:
    """Por que não tentar, ou ``None``. Um bot nosso só impede se está na call da pessoa ou entrando nela; ``player`` é o deste pedido."""
    bans = bans_of(service.pool)
    if service._banned(user_id) or (bans is not None and bans.is_banned(guild_id)):
        return "banned"
    for bot in service.pool.get_all_bots():
        voice, channel = voice_channel(bot, guild_id, user_id), bot_channel(bot, guild_id)
        existing = bot.music.players.get(guild_id)
        going = existing.channel_id if existing is not None and existing is not player else None
        if voice is not None and voice.id == (channel.id if channel is not None else going):
            return "already_here"
    return None


async def join_activity(service: PlayerControlService, guild_id: int, user_id: int) -> None:
    request, refused = object(), "error"
    try:
        async with service.creating(guild_id):
            refused = await _join(service, guild_id, user_id, request)
        if refused:
            logger.info("Entrada da Activity recusada (%s)", refused)
        else:
            service._changed()
    except Exception as error:  # noqa: BLE001 - a sessão já abriu, só o tipo vai ao log
        logger.warning("Falha ao entrar na call da Activity (%s)", type(error).__name__)
    finally:
        await service.preparing.finish(request, refused=bool(refused))


async def _join(service: PlayerControlService, guild_id: int, user_id: int, request: object) -> str:
    """Entra na call da pessoa com o bot que atenderia um pedido de música dela. O código da recusa, ou ``""`` se entrou."""
    if code := _refusal(service, guild_id, user_id):
        return code
    call = await bring_player(
        service.pool,
        Actor(user_id, "activity", guild_id),
        guild_id,
        checked=False,
        now=service.now(),
        mark=lambda player, made=False: service.preparing.mark(player, request, made=made),
        voice_only=True,
    )
    if isinstance(call, Refused):
        return call.code
    bot, player = call.bot, call.player
    async with service._hold(player):
        # A pessoa, as permissões e a lotação podem ter mudado durante a criação.
        data = await read_guild_data(bot, guild_id)
        place = look(call, user_id)
        if isinstance(place, str):
            return place
        if not isinstance(place.channel, disnake.VoiceChannel):
            return "not_in_voice"
        if bot_channel(bot, guild_id) is not None or player.is_connected:
            return "already_here"
        if player._session_resuming:
            return "resuming"
        if not is_idle(player):
            return "no_free_bot"  # perdeu a call dele ou carrega música para outra: a fila não vem tocar nesta
        if code := _refusal(service, guild_id, user_id, player):
            return code
        if refused := join_refusal(bot, bot.get_guild(guild_id), place.channel, data):
            return refused.code
        await join(player, join_voice(player, place.channel), service.now())
        if player.current is None and not player.queue:  # um pedido pode ter chegado durante a entrada
            from empiremuse.utils.music.models.playback_steps import go_idle

            await go_idle(player)
    return ""


async def join_after_entry(service: PlayerControlService, guild_id: int, user_id: int) -> None:
    """A pessoa entrou numa call com a Activity já aberta. O mesmo evento chega por cada bot, e os outros caem nesta espera."""
    try:
        await service.sleep(SEEN_WAIT_S)
        still_open = await service.pool.activity_instances.is_open(guild_id, user_id)
    finally:
        service._entering.discard((guild_id, user_id))  # antes de entrar: mudar de call no meio é outra entrada
    if still_open:
        await join_activity(service, guild_id, user_id)
    else:
        logger.info("Entrada da Activity recusada (%s)", "activity_closed")
