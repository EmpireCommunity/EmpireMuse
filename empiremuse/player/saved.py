"""A música guardada numa playlist da pessoa: a ficha tirada de uma faixa achada e a faixa refeita na hora de tocar.

O que foi guardado não é confiável: ao tocar, o link passa outra vez pela lista de sites e o site da faixa sai dele, nunca do documento.
A faixa vai para a fila sem os dados do Lavalink (``PartialTrack``); o player os busca quando a vez dela chega.
"""

from __future__ import annotations

from typing import Any, Optional

from empiremuse.player.snapshot import cover_to_save, plain, safe_link, song_cover, track_fields
from empiremuse.rules.node_links import YOUTUBE
from empiremuse.rules.isrc import valid_isrc
from empiremuse.rules.player_links import DESTINATION_MAX, PlayerLink, read_track_link
from empiremuse.rules.user_playlists import Item, new_id
from empiremuse.utils.music.models import PartialTrack


def track_link(track: Any) -> Optional[PlayerLink]:
    """O link da faixa como ele é guardado; ``None`` se não é o de uma faixa dos sites aceitos (o do ao vivo é o endereço local)."""
    return read_track_link(track.uri, DESTINATION_MAX)  # o nó junta a playlist ao link, que depois sai dele


def item_of(track: Any) -> Optional[Item]:
    """A ficha para guardar, ou ``None`` se o link da faixa não é o de uma faixa dos sites aceitos."""
    link = track_link(track)
    if link is None:
        return None
    fields = track_fields(track)
    return Item(
        new_id(),
        link.source,
        fields["title"],
        fields["author"],
        fields["duration_ms"],
        link.url,
        cover_to_save(track),
        valid_isrc(track.info.get("isrc")),
    )


def saved_cover(item: Item) -> Optional[str]:
    return song_cover(item.url, item.cover_url)


def item_fields(item: Item) -> dict[str, Any]:
    """A ficha para a tela. O link que não passa mais pela lista sai ``null``; o da capa nunca sai (``has_cover``)."""
    link = read_track_link(item.url)
    return {
        "item_id": item.item_id,
        "source": link.source if link is not None else plain(item.source),
        "title": plain(item.title),
        "author": plain(item.author),
        "duration_ms": item.duration_ms,
        "url": link.url if link is not None else None,
        "has_cover": saved_cover(item) is not None,
    }


def track_of(item: Item, user_id: int) -> Optional[PartialTrack]:
    """A faixa pronta para a fila, pedida por ``user_id``, ou ``None`` se o link guardado não vale. O nome da playlist é particular: não vai
    junto, porque a call inteira o veria."""
    link = read_track_link(item.url)
    if link is None:
        return None
    video = link.url.rpartition("v=")[2] if link.source == YOUTUBE else ""
    track = PartialTrack(
        uri=link.url,
        title=plain(item.title),
        author=plain(item.author),
        thumb=safe_link(item.cover_url) or "",
        duration=item.duration_ms or 0,
        requester=user_id,
        source_name=link.source,
        identifier=video,
        ytid=video,
    )
    track.info["isStream"] = item.duration_ms is None
    if item.isrc is not None:
        track.info["isrc"] = item.isrc
    return track
