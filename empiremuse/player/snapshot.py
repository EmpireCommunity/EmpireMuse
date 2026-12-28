"""O estado do player como a tela o vê (contrato do player, I3): as seções comuns, iguais para a call inteira, e ``me``, o que muda por
pessoa. Só lê: nada aqui promove, vota ou guarda.

``me.can`` sai das regras puras que o ``PlayerControlService`` usa (``authority``, ``votes`` e ``rules/skip_vote``); só orienta a tela, o
serviço decide de novo. Todo texto de fora passa por ``clean_text`` com um teto; link só ``https``, e nunca o endereço local da rádio.
"""

from __future__ import annotations

import re
from itertools import islice
from typing import Any, NamedTuple, Optional
from urllib.parse import urlsplit

from empiremuse.player.authority import Door, EndAction, Standing, control_power, end_door, radio_back, real_dj
from empiremuse.player.call import Call, call_has_dj, read_standing
from empiremuse.player.queue_rules import free_slots
from empiremuse.player.requests import Request, visible_to
from empiremuse.player.service import in_radio, nothing_on, track_id_of
from empiremuse.player.votes import call_listeners, nothing_before
from empiremuse.rules.node_links import SOUNDCLOUD_HOSTS, YOUTUBE_HOSTS
from empiremuse.rules.player_links import DESTINATION_MAX, read_track_link
from empiremuse.rules.radio_stations import valid_uuid
from empiremuse.rules.servers import approval_on
from empiremuse.rules.skip_vote import Action, eligible_voters, recount, tally, votes_needed
from empiremuse.rules.spotify_links import is_song_art, song_link
from empiremuse.rules.text import clean_legacy_text, has_control_or_format, stored_text, visible_text
from empiremuse.rules.usage import clean_text
from empiremuse.utils.music.live_mark import is_live

TEXT_MAX = 100  # título, artista, estação, servidor e canal
NAME_MAX = 32  # nome de pessoa (o teto do Discord)
SOURCE_MAX = 32
LINK_MAX = 500
QUEUE_PAGE = 200  # músicas por mensagem; o resto por ``GET /player?offset=``
_LISTED_HOSTS = YOUTUBE_HOSTS | SOUNDCLOUD_HOSTS
_LIST_IN_LINK = re.compile(r"[?&](?:in|list)=.*")  # o que o ``LavalinkTrack`` junta ao link
CLOCK_SLACK_MS = 1_500  # o relógio só é mandado de novo se a posição real se afastou disso da que a tela calcula


class Scene(NamedTuple):
    """A call de um player lida uma vez, para montar as seções comuns e o ``me`` de cada pessoa."""

    call: Call
    guild: Any
    channel: Any
    guild_data: Any
    has_dj: bool
    eligible: frozenset[int]

    @property
    def player(self) -> Any:
        return self.call.player


def read_scene(call: Call, guild_data: Any) -> Optional[Scene]:
    """``None`` se o bot não está mais nessa call ou o cache dela pode estar velho."""
    guild = call.bot.get_guild(call.guild_id)
    channel = getattr(getattr(getattr(guild, "me", None), "voice", None), "channel", None)
    listeners = call_listeners(call.player)
    if listeners is None or channel is None or channel.id != call.channel_id:
        return None
    has_dj = call_has_dj(call.player, channel)
    return Scene(call, guild, channel, guild_data, has_dj, eligible_voters(listeners))


# ---------------------------------------------------------------------- textos, links e pessoas


def plain(value: Any, limit: int = TEXT_MAX) -> str:
    """Texto de fora para a tela: uma linha, só com o que aparece (``visible_text``), até ``limit`` caracteres."""
    raw = clean_legacy_text("" if value is None else str(value))
    text = clean_text(raw, len(raw))  # as cores de terminal saem inteiras, antes de o ESC virar espaço
    return clean_text(text if text.isascii() else visible_text(text), limit)


def safe_link(url: Any) -> Optional[str]:
    """O link se é ``https`` de um domínio, sem usuário nem porta; senão ``None``."""
    if not isinstance(url, str) or len(url) > LINK_MAX or "\\" in url or " " in url or has_control_or_format(url):
        return None
    try:
        parts = urlsplit(url)
        host, port = parts.hostname or "", parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or port is not None or "@" in parts.netloc or not host.isascii():
        return None
    domain = host.rpartition(".")[2]
    return url if "." in host and domain and not domain.isdecimal() and "[" not in parts.netloc else None


def song_url(uri: Any) -> Optional[str]:
    """O link da música sozinha: a faixa leva junto o da lista por onde foi aberta, que pode ser particular ou do servidor."""
    if (link := read_track_link(uri, DESTINATION_MAX)) is not None:
        return link.url
    link_out = safe_link(uri)
    if link_out is not None and urlsplit(link_out).hostname in _LISTED_HOSTS:
        return _LIST_IN_LINK.sub("", link_out)
    return link_out


def _avatar(user: Any) -> Optional[str]:
    return getattr(getattr(user, "avatar", None), "key", None)


def _requester(track: Any, scene: Scene) -> Optional[dict[str, Any]]:
    """Quem pediu; ``None`` na música que o bot escolheu."""
    user_id = track.requester
    return None if not user_id or user_id == scene.call.bot.user.id else _person(user_id, scene)


def _person(user_id: int, scene: Scene) -> dict[str, Any]:
    """O id fica mesmo se a pessoa saiu do servidor."""
    member = scene.guild.get_member(user_id)
    name = plain(member.display_name, NAME_MAX) if member is not None else None
    return {"id": str(user_id), "name": name, "avatar": _avatar(member)}


# ---------------------------------------------------------------------- seções comuns


def own_cover(url: Any, image: Any, collection: Any = None) -> Optional[str]:
    """A imagem guardada, se é a da música: numa do Spotify ela pode ser a da playlist (``is_song_art``)."""
    if song_link(url) is not None and not is_song_art(image, collection):
        return None
    return safe_link(image)


def song_cover(url: Any, image: Any, collection: Any = None) -> Optional[str]:
    """O que se pede a ``PlayerCovers``: a imagem da música ou, numa do Spotify sem a dela, o link da música, por onde a capa é achada."""
    if (own := own_cover(url, image, collection)) is not None:
        return own
    link = song_link(url)
    return link.url if link is not None else None


def _track_images(track: Any) -> tuple[Any, Any, Any]:
    try:
        image = track.thumb
    except KeyError:  # faixa sem capa no que o nó mandou
        image = None
    return track.uri, image, getattr(getattr(track, "playlist", None), "thumb", None)


def cover_link(track: Any) -> Optional[str]:
    """O endereço da capa, que nunca sai do bot: a tela pede a imagem pelo id da música. A do ao vivo é a da rádio, não a da faixa."""
    return None if is_live(track) else song_cover(*_track_images(track))


def cover_to_save(track: Any) -> Optional[str]:
    """A imagem que vai com a música para uma playlist da pessoa ou para as mais tocadas."""
    return None if is_live(track) else own_cover(*_track_images(track))


def _has_cover(track: Any) -> bool:
    return cover_link(track) is not None


def track_fields(track: Any) -> dict[str, Any]:
    """A ficha da música sem dizer quem a pediu: a do player, a da fila e a de um resultado de busca."""
    stream = bool(track.is_stream)
    return {
        "id": track.unique_id,
        "title": plain(track.single_title),
        "author": plain(track.author),
        "duration_ms": None if stream else int(track.duration),
        "stream": stream,
        "source": plain(track.info.get("sourceName"), SOURCE_MAX),
        "has_cover": _has_cover(track),
        "autoplay": bool(track.autoplay),
    }


def found_item(track: Any, ref: str) -> dict[str, Any]:
    """A música de uma busca ou de uma lista: ninguém a pediu ainda, e o ``ref`` é de quem a viu."""
    return {**track_fields(track), "requester": None, "url": song_url(track.uri), "ref": ref}


def _item(track: Any, scene: Scene) -> dict[str, Any]:
    return {**track_fields(track), "requester": _requester(track, scene)}


def track_section(scene: Scene) -> Optional[dict[str, Any]]:
    """A música atual. No ao vivo o título e o nome vêm da rádio: a faixa só tem o endereço local, que nunca sai."""
    track = scene.player.current
    if track is None:
        return None
    if not is_live(track):
        return {**_item(track, scene), "url": song_url(track.uri)}
    mode = scene.player.radio_mode
    name, title = _stored(getattr(mode, "name", "")), _stored(getattr(mode, "title", ""))
    live = {"title": title or name, "author": name, "duration_ms": None, "stream": True, "source": "radio"}
    return {**_item(track, scene), **live, "has_cover": False, "url": None}


def _stored(value: Any) -> str:
    return stored_text(value, TEXT_MAX, markdown=False)  # a rádio guarda nome e título já escapados


def queue_section(scene: Scene, offset: int = 0) -> dict[str, Any]:
    queue = scene.player.queue
    items = [_item(track, scene) for track in islice(queue, offset, offset + QUEUE_PAGE)]
    return {"version": queue.version, "total": len(queue), "offset": offset, "items": items}


def queue_people(scene: Scene) -> dict[int, Any]:
    """Nome e avatar, agora, de quem pediu as músicas da primeira página: o que muda em ``queue_section`` sem mudar a versão da fila."""
    asked = {track.requester for track in islice(scene.player.queue, QUEUE_PAGE)}
    members = {user_id: scene.guild.get_member(user_id) for user_id in asked}
    return {
        uid: (member.display_name, _avatar(member)) if member is not None else None for uid, member in members.items()
    }


def clock_section(player: Any, now_ms: int) -> Optional[dict[str, Any]]:
    """A posição em ``at_ms``: a tela soma o tempo que passou vezes ``rate``. ``last_update`` 0 é a música que o nó ainda não relatou:
    ela está onde começa."""
    current = player.current
    if current is None:
        return None
    speed = player.filters.get("timescale") or {}
    rate = float(speed.get("speed", 1.0)) * float(speed.get("rate", 1.0))
    position = float(player.last_position)
    if not player.paused and player.last_update:
        position += (now_ms - player.last_update) * rate
    limited = position if current.is_stream else min(position, current.duration)
    return {"position_ms": max(0, int(limited)), "at_ms": now_ms, "rate": rate, "paused": bool(player.paused)}


def same_clock(shown: Optional[dict[str, Any]], now: Optional[dict[str, Any]], *, reported: bool = True) -> bool:
    """A tela, contando sozinha a partir de ``shown``, está no lugar de ``now``? Sem relato do nó (``reported``), ``now`` é só o começo da
    música: a tela que já o recebeu segue contando, em vez de voltar para ele."""
    if shown is None or now is None:
        return shown is now
    if (shown["rate"], shown["paused"]) != (now["rate"], now["paused"]):
        return False
    if not reported:
        return shown["position_ms"] == now["position_ms"]
    elapsed = 0 if shown["paused"] else (now["at_ms"] - shown["at_ms"]) * shown["rate"]
    return abs(shown["position_ms"] + elapsed - now["position_ms"]) <= CLOCK_SLACK_MS


def _state(player: Any) -> str:
    if player.current is None:
        return "idle"
    return "paused" if player.paused else "playing"


def _votes(scene: Scene) -> Any:
    """Os votos que valem para a música de agora, só entre quem pode votar."""
    votes = scene.player.votes
    return recount(votes, track_id_of(scene.player) or votes.track_id, scene.eligible)


def _radio(pool: Any, player: Any) -> Optional[dict[str, Any]]:
    jukebox = getattr(getattr(pool, "radio", None), "jukebox", None)
    if jukebox is None:
        return None
    if (live := jukebox.view(player)) is not None:
        vote = live.vote
        return {
            "kind": "live",
            "name": _stored(live.name),
            "since_ms": int(live.since * 1000),
            "on_air": bool(live.on_air),
            "station_id": live.uuid if valid_uuid(live.uuid) else None,
            "vote": vote and {"votes": vote.votes, "needed": vote.needed, "expires_ms": int(vote.expires_at * 1000)},
        }
    if (station := jukebox.station_view(player)) is not None:
        name, since = plain(station.name), int(station.since * 1000)
        on_air = bool(station.playing)  # a estação do servidor e o gênero não têm id no diretório público
        return {"kind": "station", "name": name, "since_ms": since, "on_air": on_air, "station_id": None, "vote": None}
    return None


def common_sections(pool: Any, scene: Scene) -> dict[str, Any]:
    """O que a call inteira vê, menos ``queue`` e ``clock``, que quem manda refaz só quando mudam."""
    player, guild, channel, user = scene.player, scene.guild, scene.channel, scene.call.bot.user
    votes = _votes(scene)
    counts = {action.value: tally(votes, action, scene.eligible).given for action in Action}
    return {
        "state": _state(player),
        "call": {
            "guild": {"id": str(guild.id), "name": plain(guild.name), "icon": getattr(guild.icon, "key", None)},
            "channel": {"id": str(channel.id), "name": plain(channel.name)},
            "humans": sum(not member.bot for member in channel.members),
        },
        "bot": {"id": str(user.id), "name": plain(user.name, NAME_MAX), "avatar": _avatar(user)},
        "track": track_section(scene),
        "vote": {"needed": votes_needed(len(scene.eligible)), **counts},
        "radio": _radio(pool, player),
        "modes": {
            "loop": player.loop or "off",
            "autoplay": bool(player.autoplay),
            "volume": int(player.volume),
            "restricted": bool(player.restrict_mode),
            "approval": approval_on(scene.guild_data),
        },
    }


# ---------------------------------------------------------------------- por pessoa


def _back(scene: Scene, standing: Standing, control: bool, words: dict[Door, str]) -> str:
    player, radio = scene.player, in_radio(scene.player)
    if nothing_before(player):  # recomeçar a música: regra de DJ
        return "direct" if control and player.current is not None and not radio else "no"
    door = end_door(EndAction.BACK, standing, others_in_queue=False)
    playing, queued = player.current is not None, bool(player.queue)
    if radio and radio_back(standing, door, playing=playing, queued=queued, leave_radio=True) is not None:
        return "no"
    return words[door]


def _request(request: Request, scene: Scene) -> dict[str, Any]:
    """Um pedido na tela: a primeira música e quantas são. A capa sai só para quem pode ver o pedido (``requested_track``)."""
    return {
        "id": request.id,
        "track": {**track_fields(request.tracks[0]), "requester": _person(request.user_id, scene)},
        "total": len(request.tracks),
        "expires_ms": request.expires_ms,
    }


def _add(scene: Scene, *, dj: bool, control: bool) -> str:
    """Quem está na call pede música, também no modo restrito. ``no``: só com a rádio ao vivo no ar, que quem não controla não para."""
    if approval_on(scene.guild_data) and not dj:
        return "ask"
    return "no" if not control and scene.player.radio_mode is not None else "queue"


def me_section(scene: Scene, member: Any, *, others_in_queue: bool, roles_known: bool = True) -> dict[str, Any]:
    """``voted`` e ``can`` da pessoa, e os pedidos que ela pode ver: todos para o DJ de verdade, só os próprios para os outros. ``others_in_queue`` é a conta de ``call.others_in_queue``, que percorre a fila: quem manda a guarda
    por versão da fila. ``roles_known``: a configuração do servidor foi lida agora há pouco; sem isso o cargo DJ não mostra os pedidos dos
    outros.
    ``no`` em ``skip``, ``back`` e ``stop`` é não poder nem votar agora; quem já votou vê isso em ``voted``."""
    player, votes = scene.player, _votes(scene)
    standing = read_standing(member, player, scene.channel, scene.guild_data)
    control = control_power(standing, call_has_dj=scene.has_dj).allowed
    may_vote = member.id in scene.eligible and not votes.closed
    words = {Door.DIRECT: "direct", Door.VOTE: "vote" if may_vote else "no", Door.FORBID: "no"}
    if nothing_on(player):
        stop = "direct" if control else "no"
    else:
        stop = words[end_door(EndAction.STOP, standing, others_in_queue=others_in_queue)]
    skip = "no" if player.current is None else words[end_door(EndAction.SKIP, standing, others_in_queue=False)]
    dj = real_dj(standing)
    sees_all = dj if roles_known else real_dj(standing._replace(dj_role=False))
    requests = visible_to(player, scene.channel, member.id, dj=sees_all)
    asking = {"requests": [_request(request, scene) for request in requests]}
    return {
        "voted": sorted(ballot.action.value for ballot in votes.ballots if ballot.user_id == member.id),
        "can": {
            "control": control,
            "skip": skip,
            "back": _back(scene, standing, control, words),
            "stop": stop,
            "queue": dj,
            "add": _add(scene, dj=dj, control=control),
            "add_left": None if dj else free_slots(scene.player.queue, scene.player.requests.items, member.id),
        },
        **(asking if requests or approval_on(scene.guild_data) else {}),
    }
