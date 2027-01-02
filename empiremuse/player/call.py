"""Achar a call de quem controla o player e conferir que a pessoa ainda está nela (núcleo 2, PT-02, PT-04, PT-05).

Servidor, membro, canal e quem vota vêm sempre de ``bot.get_guild`` do bot que toca, lidos de novo a cada vez: um READY novo troca os
objetos ``Guild``, e um guardado ficaria velho. Com o shard do servidor fora (``gateway_up``) o cache pode estar velho: nada
é lido como estado e toda ação é recusada.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from typing import TYPE_CHECKING, Any, NamedTuple, Optional, Union

from empiremuse.player.authority import Standing
from empiremuse.serialization.session import MAX_DJ
from empiremuse.utils.db import DBModel

if TYPE_CHECKING:
    from empiremuse.utils.client import BotCore, BotPool

GUILD_DATA_DEADLINE_S = 1.0


class Sighting(NamedTuple):
    """Um bot que vê a pessoa na call em que ele toca."""

    bot_id: int
    guild_id: int
    channel_id: int


AMBIGUOUS = Sighting(0, 0, 0)


def choose_call(sightings: list[Sighting]) -> Optional[Sighting]:
    """A call da pessoa. Dois players na mesma call: o primeiro bot (a ordem é a do ``identifier``). Duas calls diferentes (caches
    que discordam, ou voz em outro servidor): ``AMBIGUOUS``."""
    if not sightings:
        return None
    calls = {(sighting.guild_id, sighting.channel_id) for sighting in sightings}
    return sightings[0] if len(calls) == 1 else AMBIGUOUS


class Call(NamedTuple):
    """O player achado. ``channel_id`` é a call do bot; ``None`` só no ``stop`` com o bot fora da call. ``joining``: o bot
    ainda vai entrar em ``channel_id``, a call de quem pediu."""

    bot: BotCore
    guild_id: int
    player: Any
    channel_id: Optional[int]
    joining: bool = False


class Place(NamedTuple):
    """A pessoa e a call lidas agora do cache do bot que toca."""

    member: Any
    channel: Any


async def read_guild_data(bot: Any, guild_id: int) -> Any:
    """A configuração do servidor, com prazo (``TimeoutError``): passado ele a leitura é cancelada e solta a trava do servidor."""
    async with asyncio.timeout(GUILD_DATA_DEADLINE_S):
        return await bot.get_data(guild_id, db_name=DBModel.guilds)


def bot_channel(bot: Any, guild_id: int) -> Any:
    """A call em que o bot está agora neste servidor, ou ``None``."""
    guild = bot.get_guild(guild_id)
    return getattr(getattr(getattr(guild, "me", None), "voice", None), "channel", None)


def _players(bot: Any, guild_id: Optional[int]) -> list[tuple[int, Any]]:
    """Os players deste bot que uma pessoa controla (o da rádio 24 h não é controlado por aqui)."""
    players = bot.music.players
    found = list(players.items()) if guild_id is None else [(guild_id, players.get(guild_id))]
    return [(gid, player) for gid, player in found if player is not None and getattr(player, "radio_id", None) is None]


def voice_channel(bot: Any, guild_id: int, user_id: int) -> Any:
    guild = bot.get_guild(guild_id)
    member = guild.get_member(user_id) if guild is not None else None
    return getattr(getattr(member, "voice", None), "channel", None)


def voice_guild(pool: BotPool, user_id: int) -> Optional[int]:
    """O servidor em que a pessoa está numa call, visto pelos gateways (o painel não diz o servidor). O cache de um gateway fora pode
    estar velho: ele só vale se nenhum outro a vê (e quem traz o bot responde ``bot_unavailable``)."""
    seen = [
        (bot.gateway_up(guild.id), guild.id)
        for bot in pool.get_all_bots()
        for guild in (bot.guilds if bot.user else ())
        if voice_channel(bot, guild.id, user_id) is not None
    ]
    return next((guild_id for up, guild_id in seen if up), seen[0][1] if seen else None)


def in_voice(pool: BotPool, guild_id: int, user_id: int) -> bool:
    """A pessoa está agora numa call deste servidor? O cache de um gateway fora pode estar velho: não conta."""
    return any(
        bot.user and bot.gateway_up(guild_id) and voice_channel(bot, guild_id, user_id) is not None
        for bot in pool.get_all_bots()
    )


def pool_in_guild(pool: BotPool, guild_id: int) -> Optional[bool]:
    """Algum bot do pool está no servidor? ``False`` só com todos os bots no ar; ``None`` sem como saber: um bot que não subiu ou caiu pode
    ser o que está lá. Um servidor indisponível continua no cache e conta."""
    bots = pool.get_all_bots()
    if any(bot.get_guild(guild_id) is not None for bot in bots):
        return True
    if not bots or pool.failed_bots or not all(bot.guilds_known(guild_id) for bot in bots):
        return None
    return False


def away_code(pool: BotPool, guild_id: Optional[int]) -> str:
    """O código de quem não é visto numa call. ``guild_id``: o servidor da sessão da Activity (``None`` no painel)."""
    if guild_id is None or (present := pool_in_guild(pool, guild_id)):
        return "not_in_voice"
    return "bot_unavailable" if present is None else "bot_not_in_server"


def person_guild(pool: BotPool, user_id: int) -> Optional[int]:
    """O servidor da call da pessoa, com player ou sem; ``None`` fora de uma call ou com os gateways em desacordo."""
    call = resolve_call(pool, user_id, None)
    if isinstance(call, Call):
        return call.guild_id
    return voice_guild(pool, user_id) if call != "ambiguous_call" else None


def _away(bots: list[Any], user_id: int, guild_id: Optional[int]) -> Optional[Call]:
    """O player vivo com o bot fora da call, para quem está em alguma call daquele servidor (só o ``stop`` aceita)."""
    for bot in bots:
        for gid, player in _players(bot, guild_id):
            if bot.gateway_up(gid) and bot_channel(bot, gid) is None and voice_channel(bot, gid, user_id) is not None:
                return Call(bot, gid, player, None)
    return None


def away_player(pool: BotPool, guild_id: int, user_id: int) -> Optional[Call]:
    """O player vivo com o bot fora da call, para o clique no painel da Jukebox, que não diz de que bot é: o da última call do player em
    que a pessoa está; senão o único que perdeu a call, se ela está em alguma call do servidor."""
    away = []
    for bot in sorted(pool.get_all_bots(), key=lambda b: b.identifier):
        if bot.user and (call := _away([bot], user_id, guild_id)) is not None:
            away.append((call, voice_channel(bot, guild_id, user_id).id))
    for call, voice_id in away:
        if getattr(getattr(call.player, "last_channel", None), "id", None) == voice_id:
            return call
    return away[0][0] if len(away) == 1 else None


def resolve_call(
    pool: BotPool,
    user_id: int,
    guild_id: Optional[int] = None,
    *,
    bot_id: Optional[int] = None,
    bot_away: bool = False,
) -> Union[Call, str]:
    """O player da call em que ``user_id`` está, ou o código da recusa. Os comandos passam o servidor e o bot que já resolveram
    (``bot_id``: com dois bots na mesma call, vale o da mensagem apertada); sem eles (painel) decide a voz vista pelos gateways, e duas
    calls diferentes são ``ambiguous_call``. ``bot_away``: aceita o player com o bot fora da call."""
    bots = [
        bot
        for bot in sorted(pool.get_all_bots(), key=lambda b: b.identifier)
        if bot.user and bot_id in (None, bot.user.id)
    ]
    found: dict[Sighting, Call] = {}
    unreadable = False
    for bot in bots:
        for gid, player in _players(bot, guild_id):
            if not bot.gateway_up(gid) or bot.get_guild(gid) is None:
                unreadable = True  # o cache deste servidor pode estar velho: não conta como estado
                continue
            channel = bot_channel(bot, gid)
            if channel is not None and user_id in channel.voice_states:
                found[Sighting(bot.user.id, gid, channel.id)] = Call(bot, gid, player, channel.id)
    chosen = choose_call(list(found))
    if chosen == AMBIGUOUS:
        return "ambiguous_call"
    if chosen is not None:
        return found[chosen]
    if unreadable:
        return "bot_unavailable"
    if bot_away and bot_id is not None and (call := _away(bots, user_id, guild_id)) is not None:
        return call
    if guild_id is not None and any(voice_channel(bot, guild_id, user_id) is not None for bot in bots):
        return "no_player"
    # com ``bot_id`` é um comando, que já tem o bot no servidor
    return away_code(pool, guild_id if bot_id is None else None)


def call_songs(pool: BotPool, user_id: int, guild_id: Optional[int], wanted: Collection[str]) -> dict[str, Any]:
    """Destas músicas, as que estão agora na call da pessoa (a atual e a fila), por id, numa passada só. É a única porta de um ``track_id``
    que veio da tela: o de outra call, o da rádio 24 h e qualquer um com o gateway fora não são achados."""
    call = resolve_call(pool, user_id, guild_id) if wanted else "no_player"
    if isinstance(call, str):
        return {}
    songs = (call.player.current, *call.player.queue)
    return {song.unique_id: song for song in reversed(songs) if song is not None and song.unique_id in wanted}


def look(call: Call, user_id: int) -> Union[Place, str]:
    """A pessoa e a call agora, se ela ainda está na call do player e o bot ainda a vê (``still_in_call`` do contrato); senão, o código.
    Lido dentro do lock antes de cada efeito, e de novo depois da resposta."""
    bot, guild_id, player, channel_id, joining = call
    guild = bot.get_guild(guild_id)
    if not bot.gateway_up(guild_id) or guild is None:
        return "bot_unavailable"
    if getattr(player, "is_closing", False) or bot.music.players.get(guild_id) is not player:
        return "no_player"
    channel = bot_channel(bot, guild_id)
    if channel is None and joining:
        channel = guild.get_channel(channel_id)
    if getattr(channel, "id", None) != channel_id:
        return "no_player"
    member = guild.get_member(user_id)
    if channel is None:
        if getattr(getattr(member, "voice", None), "channel", None) is None:
            return "not_in_voice"
        last = getattr(player, "last_channel", None)
        return Place(member, guild.get_channel(last.id) if last is not None else None)
    if member is None or user_id not in channel.voice_states:
        return "other_call"
    return Place(member, channel)


def _has_dj_role(member: Any, guild_data: Optional[dict]) -> bool:
    roles = {getattr(role, "id", None) for role in getattr(member, "roles", ())}
    return any(str(role).isdecimal() and int(role) in roles for role in (guild_data or {}).get("djroles") or ())


def read_standing(member: Any, player: Any, channel: Any, guild_data: Optional[dict]) -> Standing:
    """O ``Standing`` do membro, lido sem efeito colateral."""
    perms = getattr(member, "guild_permissions", None)
    current = getattr(player, "current", None)
    return Standing(
        staff=bool(perms and (perms.administrator or perms.manage_guild or perms.manage_channels)),
        move_members=bool(channel is not None and channel.permissions_for(member).move_members),
        dj_role=_has_dj_role(member, guild_data),
        named=member.id in getattr(player, "named_dj", ()),
        creator=member.id == getattr(player, "player_creator", None),
        auto_dj=member.id in getattr(player, "dj", ()),
        requester=current is not None and getattr(current, "requester", None) == member.id,
        restricted=bool(getattr(player, "restrict_mode", False)),
    )


def call_has_dj(player: Any, channel: Any) -> bool:
    """Alguém na call tem poder de DJ (então ninguém é promovido): como hoje, mais os nomeados."""
    for member in getattr(channel, "members", ()):
        if member.bot:
            continue
        if member.id in player.dj or member.id in player.named_dj or member.id == player.player_creator:
            return True
        if channel.permissions_for(member).move_members:
            return True
    return False


def add_dj(player: Any, user_id: int, channel: Any) -> bool:
    """Põe em ``player.dj`` sem passar de ``MAX_DJ`` (acima disto a sessão do player não é salva): com a lista cheia, sai antes
    quem não está mais na call. ``False`` se não coube."""
    if user_id not in player.dj and len(player.dj) >= MAX_DJ:
        player.dj.intersection_update(member.id for member in getattr(channel, "members", ()))
        if len(player.dj) >= MAX_DJ:
            return False
    player.dj.add(user_id)
    return True


def others_in_queue(player: Any, user_id: int) -> bool:
    """A fila tem música pedida por outra pessoa? Autoplay e estação (o bot é quem pede) não são de ninguém."""
    bot_id = getattr(getattr(getattr(player, "bot", None), "user", None), "id", None)
    return any(
        not getattr(track, "autoplay", False) and track.requester not in (user_id, bot_id) for track in player.queue
    )
