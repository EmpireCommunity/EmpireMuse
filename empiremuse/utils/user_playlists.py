"""As playlists de cada pessoa em ``global.user_playlists`` (contrato do player, I6): um documento por playlist, só do dono.

Toda leitura filtra por ``owner``: a playlist de outra pessoa é igual a uma que não existe. Toda gravação roda sob ``pool.user_locks``
(o mesmo do apagamento de dados), relê o documento e grava com compare-and-set em ``rev``; a que começou antes de um apagamento, ou cuja
sessão acabou na espera, é descartada. Quem chama busca na rede ANTES e nunca segura o lock. O log leva só o tipo da falha.

As favoritas são um documento desta coleção cujo ``_id`` sai do id da pessoa (``favorites_key``). Ele não passa daqui: para fora elas são
``FAVORITES``, e o próprio ``_id`` mandado por alguém é igual a um que não existe.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from typing import Any, NamedTuple, Optional

from empiremuse.rules.erasure import GLOBAL_DB
from empiremuse.rules.user_playlists import (
    FAVORITES,
    NO_FAVORITES,
    Changed,
    Item,
    Limits,
    Playlist,
    PlaylistFull,
    apply_ops,
    copy_name,
    favorites_from_doc,
    favorites_key,
    from_doc,
    is_id,
    new_id,
    star_ops,
    to_doc,
)

logger = logging.getLogger(__name__)

PLAYLISTS_DB = "user_playlists"
ID_TRIES = 3
STAR_TRIES = 2
# o que a lista de playlists mostra, sem trazer os títulos do banco
_SUMMARY = ("owner", "name", "description", "rev", "created_at", "updated_at")
_SUMMARY_ITEMS = (
    "item_id",
    "duration_ms",
    "cover_url",
    "url",
)  # o link também: é por ele que a capa do Spotify é achada
SUMMARY_FIELDS = {**dict.fromkeys(_SUMMARY, 1), **{f"items.{name}": 1 for name in _SUMMARY_ITEMS}}
COVER_FIELDS = {"owner": 1, "rev": 1, "items.item_id": 1, "items.cover_url": 1, "items.url": 1}


class PlaylistNotFound(Exception):
    """Não existe ou é de outra pessoa: quem chama não sabe qual dos dois."""


class PlaylistConflict(Exception):
    """A playlist mudou desde que a pessoa a leu."""

    def __init__(self, current: int) -> None:
        super().__init__("playlist conflict")
        self.current = current


class TooManyPlaylists(Exception):
    """A pessoa já tem o máximo de playlists."""


class PlaylistsUnavailable(Exception):
    """O banco falhou."""


class FavoritesDamaged(PlaylistsUnavailable):
    """O documento das favoritas existe e não pode ser lido: ele fica como está."""


class PlaylistWriteDropped(Exception):
    """Os dados da pessoa foram apagados, ou a sessão acabou, depois do começo do pedido: nada foi gravado."""


class Writer(NamedTuple):
    """Quem grava. ``read_at``: ``erasure_tombstones.now()`` do começo do pedido; ``alive``: a sessão ainda vale? ``on_write``: chamado logo
    antes de uma playlist nova ir para o banco: até ali nada foi gravado."""

    user_id: int
    read_at: float
    alive: Callable[[], bool]
    on_write: Callable[[], None] = lambda: None


Change = Callable[[Playlist], Changed]


class UserPlaylists:
    def __init__(self, pool: Any, limits: Limits, *, wall_clock: Callable[[], float] = time.time) -> None:
        self._pool, self.limits, self._wall_clock = pool, limits, wall_clock
        self._indexed = False

    def writer(self, user_id: int, alive: Callable[[], bool]) -> Writer:
        """Chamado no começo do pedido, antes de qualquer leitura ou espera."""
        return Writer(user_id, self._pool.erasure_tombstones.now(), alive)

    # ------------------------------------------------------------------ leitura

    async def summaries(self, user_id: int) -> list[Playlist]:
        """As favoritas e depois todas, da mais antiga à mais nova, com as músicas só pela metade."""
        return await self._every(user_id, SUMMARY_FIELDS)

    async def all(self, user_id: int) -> list[Playlist]:
        """O que está guardado: sem as favoritas de quem nunca deu uma estrela."""
        return [playlist for playlist in await self._every(user_id) if playlist.rev]

    async def get(self, user_id: int, playlist_id: str, *, projection: Optional[dict[str, int]] = None) -> Playlist:
        if playlist_id == FAVORITES:
            return await self.favorites(user_id)
        if not is_id(playlist_id) or playlist_id == favorites_key(user_id):
            raise PlaylistNotFound
        if not (found := self._read(await self._owned(user_id, playlist_id, projection=projection))):
            raise PlaylistNotFound
        return found[0]

    async def favorites(self, user_id: int) -> Playlist:
        """As favoritas; antes da primeira estrela, vazias e com ``rev`` 0. Ler nunca grava."""
        if not (docs := await self._owned(user_id, favorites_key(user_id))):
            return NO_FAVORITES
        if (found := favorites_from_doc(docs[0])) is None:
            logger.warning("Playlists: as favoritas de uma pessoa estão estragadas e ficaram como estão")
            raise FavoritesDamaged
        return found

    async def _every(self, user_id: int, projection: Optional[dict[str, int]] = None) -> list[Playlist]:
        key = favorites_key(user_id)
        docs = await self._owned(user_id, projection=projection)
        others = self._read([doc for doc in docs if doc.get("_id") != key])
        try:  # lidas à parte e inteiras: pela metade, umas estragadas pareceriam vazias
            return [await self.favorites(user_id), *others]
        except FavoritesDamaged:
            return others

    async def _owned(
        self, user_id: int, key: Optional[str] = None, *, projection: Optional[dict[str, int]] = None
    ) -> list[dict[str, Any]]:
        owner = str(user_id)
        wanted = {"owner": owner} if key is None else {"_id": key, "owner": owner}
        docs = await self._ask("query_data", filter=wanted, projection=projection)
        # o banco local devolve os próprios documentos dele
        return [deepcopy(doc) for doc in docs if doc.get("owner") == owner]

    @staticmethod
    def _read(docs: list[dict[str, Any]]) -> list[Playlist]:
        found = [playlist for playlist in map(from_doc, docs) if playlist is not None]
        if lost := len(docs) - len(found):  # só a conta: o documento é da pessoa
            logger.warning("Playlists: %d documento(s) sem identificação ou versão válida ficaram de fora", lost)
        return sorted(found, key=lambda playlist: (playlist.created_at, playlist.id))

    # ------------------------------------------------------------------ gravação

    async def check_room(self, user_id: int) -> None:
        """Antes de buscar na rede o que não caberia; quem decide é a conta feita com o lock."""
        await self._room(user_id)

    async def create(self, writer: Writer, name: str, items: Sequence[Item] = (), *, description: str = "") -> Playlist:
        async with self._writing(writer):
            await self._room(writer.user_id)
            return await self._insert(writer, name, tuple(items), description)

    async def copy(self, writer: Writer, playlist_id: str) -> Playlist:
        async with self._writing(writer):
            source = await self.get(writer.user_id, playlist_id)
            if (
                len(source.items) > self.limits.items
            ):  # a original passou do limite quando ele baixou: a cópia não nasce acima dele
                raise PlaylistFull
            others = await self._room(writer.user_id)
            return await self._insert(writer, copy_name(source.name, others), source.items, source.description)

    async def change(self, writer: Writer, playlist_id: str, rev: int, change: Change) -> Changed:
        """``change`` é síncrona e devolve a playlist nova; uma exceção dela sobe e nada é gravado."""
        async with self._writing(writer):
            current = await self._at(writer.user_id, playlist_id, rev)
            changed = change(current)
            if current.favorites and changed.playlist == current:
                return changed  # só pediu para pôr o que já estava nelas
            new = self._next(changed.playlist, writer.user_id)
            if not await self._save(writer.user_id, new, rev):
                await self._lost(writer.user_id, playlist_id)
            return changed._replace(playlist=new)

    async def star(self, writer: Writer, item: Item, on: bool) -> Changed:
        """Põe ou tira a estrela da música de ``item``; no mesmo estado, nada é gravado. Outro processo pode gravar entre a leitura e a
        gravação: a estrela é refeita uma vez sobre o que ele deixou, com o apagamento e a sessão conferidos de novo."""
        for _ in range(STAR_TRIES):
            async with self._writing(writer):
                current = await self.favorites(writer.user_id)
                changed = apply_ops(current, star_ops(current, item, on), self.limits.items)
                if changed.playlist == current:
                    return changed
                if not current.rev:
                    await self._index()
                new = self._next(changed.playlist, writer.user_id)
                if await self._save(writer.user_id, new, current.rev or None):
                    return changed._replace(playlist=new)
        raise PlaylistsUnavailable

    async def delete(self, writer: Writer, playlist_id: str, rev: int) -> None:
        async with self._writing(writer):
            await self._at(writer.user_id, playlist_id, rev)
            if not await self._ask("delete_doc_cas", playlist_id, expected_rev=rev):
                await self._lost(writer.user_id, playlist_id)

    @asynccontextmanager
    async def _writing(self, writer: Writer) -> AsyncIterator[None]:
        """O lock do usuário, com o apagamento e a sessão conferidos já dentro dele."""
        async with self._pool.user_locks.lock(writer.user_id):
            if self._pool.erasure_tombstones.stale(writer.user_id, writer.read_at) or not writer.alive():
                raise PlaylistWriteDropped
            yield

    async def _at(self, user_id: int, playlist_id: str, rev: int) -> Playlist:
        current = await self.get(user_id, playlist_id)
        if current.rev != rev:
            raise PlaylistConflict(current.rev)
        return current

    async def _lost(self, user_id: int, playlist_id: str) -> None:
        """Outro processo gravou entre a leitura e a gravação: a versão de agora, ou "não existe" se ele a apagou."""
        raise PlaylistConflict((await self.get(user_id, playlist_id)).rev)

    async def _room(self, user_id: int) -> list[str]:
        """Os nomes das que existem, se cabe mais uma. Na gravação é contado com o lock: duas abas não passam do limite juntas."""
        docs = await self._ask("query_data", filter={"owner": str(user_id)}, projection={"name": 1})
        key = favorites_key(user_id)  # as favoritas não contam: a primeira estrela sempre cabe
        names = [str(doc.get("name")) for doc in docs if doc.get("_id") != key]
        if len(names) >= self.limits.playlists:
            raise TooManyPlaylists
        return names

    async def _insert(self, writer: Writer, name: str, items: tuple[Item, ...], description: str) -> Playlist:
        await self._index()
        now = self._now_ms(writer.user_id)
        writer.on_write()
        for _ in range(ID_TRIES):
            new = Playlist(new_id(), name, items, 1, now, now, description)
            if await self._save(writer.user_id, new, None):
                return new
        raise PlaylistsUnavailable

    def _next(self, playlist: Playlist, user_id: int) -> Playlist:
        now = self._now_ms(user_id)
        return replace(
            playlist, rev=playlist.rev + 1, created_at=playlist.created_at if playlist.rev else now, updated_at=now
        )

    async def _save(self, user_id: int, playlist: Playlist, expected_rev: Optional[int]) -> bool:
        """``expected_rev=None``: só se ainda não existe."""
        doc = to_doc(playlist, str(user_id))
        return bool(await self._ask("save_doc_cas", doc["_id"], doc, expected_rev=expected_rev))

    async def _index(self) -> None:
        """O índice de ``owner``, uma vez por processo; sem ele tudo funciona, só mais devagar."""
        if self._indexed:
            return
        try:
            await self._ask("ensure_index", "owner")
            self._indexed = True
        except PlaylistsUnavailable:
            pass  # já registrado; a próxima criação tenta de novo

    async def _ask(self, method: str, *args: Any, **kwargs: Any) -> Any:
        try:
            return await getattr(self._pool.database, method)(
                *args, db_name=PLAYLISTS_DB, collection=GLOBAL_DB, **kwargs
            )
        except Exception as error:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Playlists: o banco falhou em %s (%s)", method, type(error).__name__)
            raise PlaylistsUnavailable from error

    def _now_ms(self, user_id: int) -> int:
        """Nunca antes do fim de um apagamento da pessoa: com o relógio de volta, a passada 2 levaria a playlist nova."""
        return self._pool.erasure_tombstones.not_before(user_id, int(self._wall_clock() * 1000))
