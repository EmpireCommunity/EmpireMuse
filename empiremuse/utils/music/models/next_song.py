# -*- coding: utf-8 -*-
"""A próxima música do autoplay: pelo gosto da call (``rules/group_taste``), e pela reserva quando nenhuma lista de parecidas ajuda.

O autoplay não para enquanto há o que escolher, e as janelas só diminuem depois de tentar os lugares melhores (senão ele gira entre duas músicas):

1. as listas dos pontos de partida, com as janelas inteiras;
2. as mesmas, com as menos tocadas de volta;
3. as mesmas, com janelas menores;
4. a reserva: as recomendações da fonte de cada música de ``_starts`` e a busca pelo artista; todas com as janelas inteiras, depois com as menores;
5. tudo o que veio até aqui, sem janelas; por fim, também com os artistas recusados. A música recusada nunca volta.

As falhas vão ao log só pelo tipo: o endereço pode levar a chave, e os nomes dizem o que a call ouve.
"""

from __future__ import annotations

import asyncio
import random
from functools import partial
from collections.abc import Iterable
from typing import Any, NamedTuple

import empiremuse.wavelink as wavelink
from empiremuse.rules.group_taste import (
    NOW_CHOSEN_WEIGHT,
    WINDOWS,
    Seed,
    SimilarList,
    Taste,
    Windows,
    disliked,
    forgive_artists,
    open_songs,
    pick,
    ranked,
    requests,
    seeds,
    usual_marks,
)
from empiremuse.rules.radio_shuffle import Track
from empiremuse.rules.song_names import SongKey, read_names, recording_marks, song_key
from empiremuse.rules.track_counts import public_link
from empiremuse.utils.music.converters import fix_characters, md_link
from empiremuse.utils.deezer_gate import DeezerDown
from empiremuse.utils.music.deezer_song import DeezerSong
from empiremuse.utils.music.live_mark import is_live
from empiremuse.utils.music.models.helpers import logger, providers_dict
from empiremuse.utils.music.models.tracks import LavalinkPlaylist, LavalinkTrack, PartialTrack
from empiremuse.utils.music.similar_songs import NOTHING, SimilarUnavailable
from empiremuse.utils.track_blocklist import blocklist_of
from empiremuse.utils.turns import Turn

TURN_WAIT_S = 5.0  # quanto o autoplay espera a vez em cada fonte
TRIES = 3  # nomes que o Deezer pode não ter antes da reserva
BY_NAME = "last.fm"  # a fonte de uma faixa que só tem nome: o nó procura o áudio
FORGOTTEN = "taste_forgotten"
SOURCE_S = 15  # uma fonte da reserva que não responde não prende o player
RESERVE_S = SOURCE_S * 2
SPOTIFY_RESULTS = 10
STARTS = 3  # músicas, cada uma de um artista, de que a reserva parte


class Choice(NamedTuple):
    track: Any | None
    error: Exception | None = None  # por que a reserva não trouxe nada, para o aviso no canal


def names_of(track: Any) -> Track | None:
    """O artista e o título de uma faixa do player, só para comparar aqui dentro; ``None`` para ao vivo e o que não tem nome."""
    if track is None or track.is_stream or is_live(track):
        return None
    info = track.info
    return read_names(str(info.get("sourceName") or ""), str(info.get("author") or ""), str(info.get("title") or ""))


def song_of(track: Any) -> Track | None:
    """O mesmo, mas ``None`` também para o que não pode ser contado a um serviço de fora: arquivo, áudio direto e link secreto."""
    names = names_of(track)
    return names if names is not None and public_link(track.info.get("uri")) else None


def title_of(track: Any) -> Track:
    """O artista e o título ou, sem artista, só o título do que não tem artista (as recomendações do SoundCloud): serve para não repetir uma música."""
    return names_of(track) or Track("", str(track.info.get("title") or ""))


def chosen_by_bot(player: Any, track: Any) -> bool:
    return bool(track.autoplay or track.requester == player.bot.user.id)


# ---------------------------------------------------------------------- pelo gosto da call


async def _similar(player: Any, sources: Iterable[Seed]) -> dict[SongKey, SimilarList]:
    """A lista de cada ponto de partida. A que nenhuma fonte deu agora fica vazia: valem as outras."""
    songs = player.bot.pool.similar_songs

    async def read(song: Track) -> SimilarList:
        try:
            return await songs.read(song, Turn.AUTOPLAY, TURN_WAIT_S)
        except SimilarUnavailable:
            return NOTHING

    asked = [seed.song for seed in sources]
    found = await asyncio.gather(*(read(song) for song in asked))
    return {song_key(song): rows for song, rows in zip(asked, found, strict=True)}


def _tell_artists(player: Any, tracks: Iterable[Any]) -> None:
    """Uma música do Deezer já traz o id do artista: a lista dele não precisa de busca."""
    for track in tracks:
        artist_id = (track.info.get("extra") or {}).get("artist_id")
        if track.info.get("sourceName") == "deezer" and isinstance(artist_id, int) and (names := names_of(track)):
            player.bot.pool.deezer_songs.know_artist(names.artist, artist_id)


async def _by_taste(
    player: Any, now: Any, starts: list[Any], out: set[SongKey], rng: random.Random
) -> tuple[Any | None, list[Any]]:
    """A escolhida ou, sem ela, tudo o que as listas trouxeram (também o que as recusas puxam para baixo), para o último recurso."""
    songs, deezer, taste = player.bot.pool.similar_songs, player.bot.pool.deezer_songs, player.taste
    sources = seeds(song_of(now), taste, player.people_here())
    if not sources:  # tudo o que tocou foi recusado, ou não era de ninguém da call
        sources = [Seed(song, NOW_CHOSEN_WEIGHT) for song in map(song_of, starts) if song is not None][:1]
    _tell_artists(player, [track for track in (now, *player.asked_tracks.values()) if track is not None])
    lists = await _similar(player, sources)
    # a lista de um ponto de partida não pesa contra ela mesma: no Deezer, a de outra música do mesmo artista é a mesma
    against = [known for song in disliked(taste) if (known := songs.known(song)) not in lists.values()]
    whole = ranked(sources, lists, against, unheard=True)
    steps = [(ranked(sources, lists, against), WINDOWS[0]), *((whole, windows) for windows in WINDOWS)]
    skipped, blocked, tries = set(out), set(), TRIES
    for found, windows in steps:
        while tries and (song := pick(found, player.taste, skipped, rng, windows)) is not None:
            try:
                match = await deezer.find(song, Turn.AUTOPLAY, TURN_WAIT_S)
            except DeezerDown:
                return _by_name(player, song), []
            if match is not None:
                if _allowed(player, [chosen := deezer_track(player, match)]):
                    return chosen, []
                blocked.add(song_key(song))  # nem pelo nome, no último recurso
            skipped.add(song_key(song))
            tries -= 1
    heard = [scored.song for scored in ranked(sources, lists, unheard=True)]
    heard = [song for song in heard if song_key(song) not in blocked]
    return None, _allowed(
        player,
        [deezer_track(player, known) if (known := deezer.known(song)) else _by_name(player, song) for song in heard],
    )


def _allowed(player: Any, tracks: list[Any]) -> list[Any]:
    """Sem as bloqueadas pelo dono: senão o autoplay as escolheria de novo a cada vez."""
    return blocklist_of(player.bot.pool).only_allowed(tracks)


# ---------------------------------------------------------------------- faixas


def _partial(player: Any, **fields: Any) -> PartialTrack:
    return PartialTrack(requester=player.bot.user.id, autoplay=True, **fields)


def _by_name(player: Any, song: Track) -> PartialTrack:
    return _partial(player, title=song.title, author=song.artist, source_name=BY_NAME)


def deezer_track(player: Any, song: DeezerSong) -> PartialTrack:
    track = _partial(
        player,
        uri=song.link,
        author=song.artist,
        title=song.title,
        thumb=song.cover,
        duration=song.duration_ms,
        source_name="deezer",
        identifier=song.id,
    )
    if song.isrc:
        track.info["isrc"] = song.isrc
    track.info["extra"].update(
        artist_id=song.artist_id,
        authors=[fix_characters(song.artist)],
        authors_md=md_link(song.artist, f"https://www.deezer.com/artist/{song.artist_id}"),
    )
    return track


def _spotify_url(obj: object) -> str:
    """A URL do Spotify de um objeto da API, ou vazia."""
    urls = obj.get("external_urls") if isinstance(obj, dict) else None
    return (urls.get("spotify") or "") if isinstance(urls, dict) else ""


def spotify_tracks(player: Any, result: object) -> list[PartialTrack]:
    """As faixas da busca do Spotify; a que veio sem id ou link sai."""
    page = result.get("tracks") if isinstance(result, dict) else None
    items = page.get("items") if isinstance(page, dict) else None
    found = []
    for item in items if isinstance(items, list) else []:
        uri = _spotify_url(item)
        if not uri or not item.get("id"):
            continue
        artists = [artist for artist in item.get("artists") or [] if isinstance(artist, dict) and artist.get("name")]
        album = item.get("album") if isinstance(item.get("album"), dict) else {}
        images = album.get("images") or []
        track = _partial(
            player,
            uri=uri,
            author=artists[0]["name"] if artists else "Unknown Artist",
            title=item.get("name") or "",
            thumb=(images[0].get("url") or "") if images and isinstance(images[0], dict) else "",
            duration=item.get("duration_ms") or 0,
            source_name="spotify",
            identifier=item["id"],
        )
        track.info["extra"].update(
            authors=[fix_characters(artist["name"]) for artist in artists],
            authors_md=", ".join(md_link(artist["name"], _spotify_url(artist)) for artist in artists),
        )
        found.append(track)
    return found


# ---------------------------------------------------------------------- reserva


async def _node_tracks(player: Any, query: str) -> list[Any]:
    found = await player.node.get_tracks(
        query,
        track_cls=LavalinkTrack,
        playlist_cls=LavalinkPlaylist,
        autoplay=True,
        requester=player.bot.user.id,
    )
    return list(getattr(found, "tracks", found) or [])


async def _soundcloud_related(player: Any, start: Any) -> list[Any]:
    ytdl = getattr(player.bot.pool, "ytdl", None)
    if ytdl is None:
        return []
    link = f"{str(start.uri).split('?')[0]}/recommended"
    page = await player.bot.loop.run_in_executor(None, lambda: ytdl.extract_info(link, download=False))
    return [
        _partial(player, uri=row["url"], title=row["title"], source_name="soundcloud", identifier=row.get("id") or "")
        for row in (page or {}).get("entries") or []
        if row.get("url") and row.get("title")
    ]


async def _related(player: Any, start: Any) -> list[Any]:
    """O que a própria fonte da música de agora recomenda."""
    source = start.info["sourceName"]
    if source == "youtube" and player.native_yt and start.ytid:
        return await _node_tracks(player, f"https://www.youtube.com/watch?v={start.ytid}&list=RD{start.ytid}")
    if source == "soundcloud":
        return await _soundcloud_related(player, start)
    from_node = "deezer" in player.node.info["sourceManagers"] and not player.bot.pool.config["FORCE_USE_DEEZER_CLIENT"]
    return await _node_tracks(player, f"dzrec:{start.identifier}") if source == "deezer" and from_node else []


async def _spotify_search(player: Any, artist: str) -> list[Any]:
    return spotify_tracks(player, await player.bot.spotify.track_search(artist, limit=SPOTIFY_RESULTS))


def _reserve_steps(player: Any, start: Any) -> Iterable[Any]:
    """As buscas da reserva, na ordem. A última é a do nome do artista."""
    yield ("related", start.info["sourceName"], start.uri), partial(_related, player, start)
    source, names = start.info["sourceName"], names_of(start)
    artist = names.artist if names else str(start.info.get("author") or "").split(",")[0]
    if not artist:
        return
    if source == "spotify" and "spotify" not in player.node.info["sourceManagers"] and player.bot.spotify:
        yield ("spotify", artist), partial(_spotify_search, player, artist)
    own = providers_dict.get(source)
    providers = [own, *(name for name in player.node.search_providers if name != own)] if own else None
    for provider in providers or player.node.search_providers:
        if not provider.startswith("jssearch"):
            query = f"{provider}:{artist}"
            yield ("node", query), partial(_node_tracks, player, query)


Candidates = list[tuple[Track, Any]]


def _candidates(start: Any, found: Iterable[Any]) -> Candidates:
    """O que uma busca trouxe, com o nome de cada faixa. Outra gravação só vale se a música de partida é uma, ou se isso é o normal da lista."""
    named = [(title_of(track), track) for track in found if not track.is_stream]
    allowed = recording_marks(title_of(start)) | usual_marks([song for song, _ in named])
    return [(song, track) for song, track in named if song.title and not recording_marks(song) - allowed]


def _first_open(found: Candidates, taste: Taste, out: set[SongKey], windows: Windows | None) -> Any | None:
    tracks: dict[SongKey, tuple[Track, Any]] = {}
    for song, track in found:
        tracks.setdefault(song_key(song), (song, track))
    left = open_songs([song for song, _ in tracks.values()], taste, out, windows)
    return tracks[song_key(left[0])][1] if left else None


async def _reserve(player: Any, starts: list[Any], heard: list[Any], out: set[SongKey]) -> Choice:
    """A primeira que serve nas buscas a partir de cada música de ``starts``: em todas com as janelas inteiras, antes de diminuí-las. Se nenhuma
    serve, o último recurso: ``heard`` (o das listas de parecidas) e o das buscas, com os artistas recusados ainda fora e depois com eles."""
    error: Exception | None = None
    brought: list[Candidates] = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + RESERVE_S
    failed: set[tuple[str, ...]] = set()
    for index, start in enumerate(starts):
        # Cada partida deixa tempo para as independentes que ainda faltam.
        now = loop.time()
        share = (deadline - now) / (len(starts) - index)
        until = now + share
        for key, step in _reserve_steps(player, start):
            if loop.time() >= until:
                break
            if key in failed:
                continue
            try:
                # A busca por artista fica com pelo menos metade da parcela da partida.
                step_until = now + share / 2 if key[0] == "related" else until
                async with asyncio.timeout_at(min(step_until, loop.time() + SOURCE_S)):
                    found = _candidates(start, _allowed(player, await step()))
            except wavelink.TrackNotFound:
                continue
            except Exception as problem:  # noqa: BLE001 - uma fonte fora não impede a próxima; só o tipo vai ao log
                logger.warning("Autoplay: uma busca da reserva falhou (%s)", type(problem).__name__)
                error = problem
                failed.add(key)
                continue
            if (track := _first_open(found, player.taste, out, WINDOWS[0])) is not None:
                return Choice(track)
            brought.append(found)
    for windows in WINDOWS[1:]:
        for found in brought:
            if (track := _first_open(found, player.taste, out, windows)) is not None:
                return Choice(track)
    everything = [*((title_of(track), track) for track in heard), *(pair for found in brought for pair in found)]
    for taste in (player.taste, forgive_artists(player.taste)):
        if (track := _first_open(everything, taste, out, None)) is not None:
            return Choice(track)
    return Choice(None, error)


# ---------------------------------------------------------------------- escolha


def _starts(player: Any, now: Any) -> list[Any]:
    """De onde a reserva parte, uma música por artista: a mais nova de cada pessoa da call, a de agora e as que já tocaram, da mais nova para a mais
    velha. Uma que o bot escolheu só vale quando não há pedido: partir dela era se afastar do gosto a cada música. As recusadas ficam por último: só
    contam quando não há outra, e seguem sem poder tocar (``open_songs``)."""
    songs = [
        track
        for track in (now, *reversed(player.played))
        if track is not None and not (track.info.get("extra") or {}).get(FORGOTTEN) and not is_live(track)
    ]
    asked = [player.asked_tracks.get(song_key(song)) for song in requests(player.taste, player.people_here())]
    now_key = song_key(title_of(now)) if now is not None else None
    asked = [track for track in asked if track is not None and song_key(title_of(track)) != now_key]
    asked += [track for track in songs if not chosen_by_bot(player, track)]
    gone = player.taste.gone - player.asked_tracks.keys()  # recusada e pedida de novo é um pedido
    refused = [track for track in songs if song_key(title_of(track)) in gone]
    wanted = [track for track in asked or songs if song_key(title_of(track)) not in gone]
    wanted = wanted or [track for track in songs if song_key(title_of(track)) not in gone]
    found: dict[object, Any] = {}
    for track in (*wanted, *refused):
        key = song_key(title_of(track))
        found.setdefault(key[0] or key, track)
    return list(found.values())[:STARTS]


async def choose_song(player: Any, now: Any, rng: random.Random) -> Choice:
    """A próxima música da call a partir de ``now`` (a que toca, ou a que acabou)."""
    out = {song_key(title_of(track)) for track in (now, *player.queue) if track is not None}
    starts, heard = _starts(player, now), []
    try:
        track, heard = await _by_taste(player, now, starts, out, rng)
    except Exception as error:  # noqa: BLE001 - o autoplay segue pela reserva; só o tipo vai ao log
        logger.warning("Autoplay: a escolha pelo gosto da call falhou (%s)", type(error).__name__)
        track = None
    choice = Choice(track) if track is not None else await _reserve(player, starts, heard, out)
    return choice if choice.track is None else Choice(_from_autoplay(player, choice.track, now))


def _from_autoplay(player: Any, track: Any, now: Any) -> Any:
    """A faixa marcada como do autoplay, com a música de que partiu para as telas ("Recomendação")."""
    extra = track.info.setdefault("extra", {})
    extra.update(autoplay=True, requester=player.bot.user.id)
    if now is not None:
        extra["related"] = {"title": now.title, "uri": now.uri}
    track.playlist = None
    return track
