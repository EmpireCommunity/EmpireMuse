"""Rotas das playlists de cada pessoa (contrato do player, I6). O dono é sempre o da sessão: a playlist de outra pessoa é o mesmo ``404``
de uma que não existe. Só existem com ``USER_PLAYLISTS`` ligada. As rotas só da estrela ficam em ``handlers_favorites.py``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import asdict, replace
from itertools import islice
from typing import Any, Optional, TypeVar

from empiremuse.api.context import ApiContext
from empiremuse.api.errors import (
    BOT_UNAVAILABLE,
    FORBIDDEN,
    SESSION_EXPIRED,
    ApiError,
    conflict,
    not_found,
    validation_failed,
)
from empiremuse.api.handlers_player import PlayerWriteHandler
from empiremuse.api.idempotency import Reply
from empiremuse.api.player_results import refusal
from empiremuse.api.session_kinds import PANEL_ONLY
from empiremuse.api.writes_player import parse_resolve
from empiremuse.api.writes_playlists import (
    SONG,
    AddSong,
    Asked,
    ByRef,
    BySaved,
    ByTrack,
    Play,
    Song,
    parse_change,
    parse_has_item,
    parse_create,
    parse_play,
    parse_rev,
)
from empiremuse.player.results import Done, Refused, Result
from empiremuse.player.saved import item_fields, item_of, saved_cover, track_of
from empiremuse.rules.user_playlists import (
    FAVORITES,
    Add,
    Item,
    ItemMissing,
    Op,
    Playlist,
    PlaylistFull,
    Removed,
    Rename,
    apply_ops,
    fit_name,
    holding,
    new_id,
    song_link,
)
from empiremuse.utils.user_playlists import (
    PlaylistConflict,
    PlaylistNotFound,
    PlaylistsUnavailable,
    PlaylistWriteDropped,
    TooManyPlaylists,
    UserPlaylists,
    Writer,
)

IMPORTED_NAME = "Playlist importada"
PLAYLIST_ID = f"([0-9a-f]{{16}}|{FAVORITES})"
COVER_ITEMS = 4  # o mosaico da playlist

T = TypeVar("T")

STORE_ERRORS = (
    PlaylistNotFound,
    PlaylistConflict,
    PlaylistWriteDropped,
    PlaylistsUnavailable,
    TooManyPlaylists,
    PlaylistFull,
    ItemMissing,
)


def _failure(error: Exception) -> ApiError:
    """A falha do store como a resposta da API."""
    if isinstance(error, PlaylistNotFound):
        return not_found()
    if isinstance(error, PlaylistConflict):
        return conflict(str(error.current))
    if isinstance(error, PlaylistWriteDropped):
        return ApiError(401, SESSION_EXPIRED)
    if isinstance(error, (TooManyPlaylists, PlaylistFull)):
        return validation_failed("limit")
    if isinstance(error, ItemMissing):
        return validation_failed(error.field)
    return ApiError(503, BOT_UNAVAILABLE)


class PlaylistsHandler(PlayerWriteHandler):
    """Base: os baldes por pessoa, o store e o que sai de uma playlist."""

    def initialize(self, ctx: ApiContext) -> None:
        super().initialize(ctx)
        self.own_limit = "playlists_read" if self.request.method == "GET" else "playlists_write"

    @property
    def user_id(self) -> int:
        return int(self.session.user.id)

    @property
    def playlists(self) -> UserPlaylists:
        assert self.ctx.playlists is not None  # sem elas as rotas não são registradas
        return self.ctx.playlists

    def writer(self) -> Writer:
        return self.playlists.writer(self.user_id, self.session_alive)

    async def run_new(self, body: Any, add: Callable[[Writer], Awaitable[Reply]]) -> None:
        """Um pedido que cria uma playlist, sem versão que impeça a segunda: o que parou, ou falhou, depois de poder ter gravado não é feito
        de novo pela mesma ``Idempotency-Key``."""
        touched: list[bool] = []
        writer = self.writer()._replace(on_write=lambda: touched.append(True))
        await self.run_write(body, lambda: add(writer), wrote=lambda: bool(touched), refusal_undoes=False)

    async def ask(self, asked: Awaitable[T]) -> T:
        """O que o store respondeu, só se a sessão ainda vale."""
        try:
            answer = await asked
        except STORE_ERRORS as error:
            raise _failure(error) from None
        self.still_here()
        return answer

    def still_here(self) -> None:
        if not self.session_alive():
            raise ApiError(401, SESSION_EXPIRED)

    # ------------------------------------------------------------------ a música que a tela pediu

    async def find(self, songs: Sequence[Song]) -> list[Item]:
        """A ficha de cada música, na ordem. A que não é achada, ou não é da pessoa, é ``400`` com o nome do campo."""
        saved = await self._saved({song.playlist_id for song in songs if isinstance(song, BySaved)})
        playing = self.playing({song.track_id for song in songs if isinstance(song, ByTrack)})
        return [self._item(song, saved, playing) for song in songs]

    async def _saved(self, playlist_ids: Iterable[str]) -> dict[str, dict[str, Item]]:
        """As músicas destas playlists da pessoa; a que não existe, ou é de outra, fica de fora."""
        found = {}
        for playlist_id in playlist_ids:
            try:
                playlist = await self.playlists.get(self.user_id, playlist_id)
            except PlaylistNotFound:
                continue
            except PlaylistsUnavailable as error:
                raise _failure(error) from None
            found[playlist_id] = {item.item_id: item for item in playlist.items}
        self.still_here()
        return found

    def _item(self, song: Song, saved: dict[str, dict[str, Item]], playing: dict[str, Any]) -> Item:
        refs, refused = self.ctx.player_refs, refusal(Refused("url_refused"))
        if isinstance(song, BySaved):
            # a playlist que não existe, a de outra pessoa e a que não tem a música dão a mesma resposta
            if (kept := saved.get(song.playlist_id, {}).get(song.item_id)) is None:
                raise validation_failed("from")
            if song_link(kept) is None:
                raise refused
            return replace(kept, item_id=new_id())
        if isinstance(song, ByRef):
            if (removed := refs.undo(self.user_id, song.ref)) is not None:
                return removed  # com o id que tinha: é assim que ela volta ao lugar
            track, field = refs.get(self.user_id, song.ref), "ref"
        else:
            track, field = playing.get(song.track_id), "track_id"
        if track is None:  # ``404`` aqui diria que a playlist não existe
            raise validation_failed(field)
        if (item := item_of(track)) is None:
            raise refused
        return item

    # ------------------------------------------------------------------ o que sai

    def summary(self, playlist: Playlist) -> dict[str, Any]:
        covers: dict[str, str] = {}
        for item in playlist.items:
            if len(covers) < COVER_ITEMS and (cover := saved_cover(item)) is not None:
                covers.setdefault(cover, item.item_id)
        return {
            **self._head(playlist),
            "count": len(playlist.items),
            "duration_ms": sum(item.duration_ms or 0 for item in playlist.items),
            "cover_items": list(covers.values()),
        }

    def detail(self, playlist: Playlist) -> dict[str, Any]:
        return {**self._head(playlist), "items": [item_fields(item) for item in playlist.items]}

    def removed(self, removed: Sequence[Removed]) -> list[dict[str, Any]]:
        """O que saiu, com o ``ref`` que o desfaz. Só depois da gravação e com a sessão conferida: um apagamento não deixa ``ref`` nenhum."""
        valid = [song_link(item) is not None for item, _ in removed]
        kept = [item for (item, _), ok in zip(removed, valid, strict=True) if ok]
        refs = iter(self.ctx.player_refs.keep_undo(self.user_id, kept) if kept else ())
        return [
            {"item_id": item.item_id, "ref": next(refs) if ok else None, "before_id": before_id}
            for (item, before_id), ok in zip(removed, valid, strict=True)
        ]

    def _head(self, playlist: Playlist) -> dict[str, Any]:
        stored = playlist.rev > 0  # as favoritas antes da primeira estrela não têm data
        return {
            "id": playlist.id,
            "name": playlist.name,
            **({"description": playlist.description} if playlist.description else {}),
            "favorites": playlist.favorites,
            "rev": playlist.rev,
            "created_at": self.ctx.iso_at(playlist.created_at / 1000) if stored else None,
            "updated_at": self.ctx.iso_at(playlist.updated_at / 1000) if stored else None,
        }


class PlaylistListHandler(PlaylistsHandler):
    """``GET /playlists``: as da pessoa, sem as músicas; com uma música, diz em quais ela já está. ``POST /playlists``: uma nova, vazia."""

    async def get(self) -> None:
        song = parse_has_item(self.query_arguments(*SONG))
        link = song_link((await self.find([song]))[0]) if song is not None else None
        found = await self.ask(self.playlists.summaries(self.user_id))
        listed = [self.summary(playlist) for playlist in found]
        if link is not None:
            for head, playlist in zip(listed, found, strict=True):
                head["has_item"] = holding(playlist, link)
                await asyncio.sleep(
                    0
                )  # conferir cada link guardado custa: a música das calls não espera por todas as playlists
            self.still_here()
        self.write({"playlists": listed, "limits": self._limits()})

    def _limits(self) -> dict[str, int]:
        return {"playlists": self.playlists.limits.playlists, "items": self.playlists.limits.items}

    async def post(self) -> None:
        body = self.json_body()
        fields = parse_create(body)

        async def add(writer: Writer) -> Reply:
            return Reply(
                201,
                self.summary(
                    await self.ask(self.playlists.create(writer, fields.name, description=fields.description or ""))
                ),
            )

        await self.run_new(body, add)


class PlaylistHandler(PlaylistsHandler):
    """``/playlists/{id}``: lê, muda (até 50 mudanças, todas ou nenhuma) e apaga. O ``rev`` já impede a mudança repetida."""

    async def get(self, playlist_id: str) -> None:
        self.write(self.detail(await self.ask(self.playlists.get(self.user_id, playlist_id))))

    async def patch(self, playlist_id: str) -> None:
        writer = self.writer()  # antes de ler qualquer coisa: um apagamento daqui em diante descarta a mudança
        rev, asked = parse_change(self.json_body())
        if playlist_id == FAVORITES and any(isinstance(op, Rename) for op in asked):
            raise ApiError(403, FORBIDDEN)
        ops, limit = await self._ops(asked), self.playlists.limits.items
        changed = await self.ask(
            self.playlists.change(writer, playlist_id, rev, lambda playlist: apply_ops(playlist, ops, limit))
        )
        self.write({**self.detail(changed.playlist), "removed": self.removed(changed.removed)})

    async def delete(self, playlist_id: str) -> None:
        if playlist_id == FAVORITES:
            raise ApiError(403, FORBIDDEN)
        rev = parse_rev(self.json_body())
        await self.ask(self.playlists.delete(self.writer(), playlist_id, rev))
        self.set_status(204)

    async def _ops(self, asked: list[Asked]) -> list[Op]:
        found = iter(await self.find([op.song for op in asked if isinstance(op, AddSong)]))
        return [Add(next(found), op.before_id) if isinstance(op, AddSong) else op for op in asked]


class PlaylistCopyHandler(PlaylistsHandler):
    """``POST /playlists/{id}/copy``: outra igual, da mesma pessoa."""

    async def post(self, playlist_id: str) -> None:
        async def add(writer: Writer) -> Reply:
            return Reply(201, self.summary(await self.ask(self.playlists.copy(writer, playlist_id))))

        await self.run_new({}, add)


class PlaylistImportHandler(PlaylistsHandler):
    """``POST /playlists/import``: guarda a lista de um link, pelas mesmas regras de ``/player/resolve``."""

    async def post(self) -> None:
        body = self.json_body()
        url = parse_resolve(body)
        self._spend(self.ctx.limits.player_resolve, self.session.user.id)

        async def add(writer: Writer) -> Reply:
            await self.ask(self.playlists.check_room(self.user_id))
            found = await self.ctx.player_search.open_list(self.actor(), url)
            self.still_here()  # o apagamento cancela a busca: a resposta é a da sessão que acabou
            if isinstance(found, Refused):
                raise refusal(found)
            valid = (item for item in map(item_of, found.tracks) if item is not None)
            items = list(islice(valid, self.playlists.limits.items))
            if not items:
                raise refusal(Refused("no_results"))
            name = fit_name(found.name, IMPORTED_NAME)
            new = await self.ask(self.playlists.create(writer, name, items))
            return Reply(
                201,
                {"playlist": self.summary(new), "added": len(items), "skipped": len(found.tracks) - len(items)},
            )

        await self.run_new(body, add)


class PlaylistPlayHandler(PlaylistsHandler):
    """``POST /playlists/{id}/play``: põe a playlist, ou só as músicas de ``items``, na fila da call, pela porta única. Cada link guardado passa de novo pelas regras de um
    link digitado: o que não passa não entra."""

    async def post(self, playlist_id: str) -> None:
        body = self.json_body()
        asked = parse_play(body)
        self.require_idempotency_key()
        self._spend(self.ctx.limits.player_queue, self.session.user.id)

        await self.run_enqueue(body, lambda touched: self._play(playlist_id, asked, touched))

    async def _play(self, playlist_id: str, asked: Play, touched: list[bool]) -> Result:
        placement, saved = asked.placement, (await self.ask(self.playlists.get(self.user_id, playlist_id))).items
        if asked.items is not None:
            by_id = {item.item_id: item for item in saved}
            if not by_id.keys() >= set(asked.items):
                raise validation_failed("items")
            saved = tuple(by_id[item_id] for item_id in asked.items)
        if not saved:
            return Refused("no_results")
        tracks = [track for track in (track_of(item, self.user_id) for item in saved) if track is not None]
        # a call e as regras do pedido primeiro: quem não pode tocar não gasta a conferência dos links, que é uma só para o bot inteiro
        if refused := await self.ctx.pool.player_control.may_enqueue(self.actor(), tracks, **asdict(placement)):
            return refused
        self.still_here()
        unsafe = await self.ctx.player_search.unsafe_links(self.user_id, (track.uri for track in tracks))
        self.still_here()
        if isinstance(unsafe, Refused):
            return unsafe
        safe = [track for track in tracks if track.uri not in unsafe]
        if not safe:
            return Refused("url_refused")
        result = await self.put_in_queue(self.actor(), safe, placement, touched)
        if isinstance(result, Done):
            skipped = result.fields["skipped"] + len(saved) - len(safe)
            return replace(result, fields={**result.fields, "skipped": skipped})
        return result


class PlaylistExportHandler(PlaylistsHandler):
    """``GET /playlists/export``: tudo o que está guardado, só na sessão do painel."""

    session_kinds = PANEL_ONLY

    def initialize(self, ctx: ApiContext) -> None:
        super().initialize(ctx)
        self.own_limit = "playlists_export"  # a resposta inteira fica na memória: não vai com as leituras

    async def get(self) -> None:
        found = await self.ask(self.playlists.all(self.user_id))
        playlists = [{**self._head(playlist), "items": [asdict(item) for item in playlist.items]} for playlist in found]
        self.set_header("Content-Type", "application/json; charset=UTF-8")
        self.write(json.dumps({"playlists": playlists}, ensure_ascii=False))


def playlist_routes() -> list[tuple[str, Any, str]]:
    """(caminho sob o prefixo, handler, caminho do OpenAPI)."""
    one = f"/playlists/{PLAYLIST_ID}"
    return [
        ("/playlists", PlaylistListHandler, "/playlists"),
        ("/playlists/import", PlaylistImportHandler, "/playlists/import"),
        ("/playlists/export", PlaylistExportHandler, "/playlists/export"),
        (one, PlaylistHandler, "/playlists/{playlist_id}"),
        (f"{one}/copy", PlaylistCopyHandler, "/playlists/{playlist_id}/copy"),
        (f"{one}/play", PlaylistPlayHandler, "/playlists/{playlist_id}/play"),
    ]
