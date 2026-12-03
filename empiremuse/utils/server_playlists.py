# -*- coding: utf-8 -*-
"""Playlists do servidor (item 17): a seção ``playlists`` do documento único, a mesma lista para todos os bots do pool.

``pool.servers.playlists`` lê e grava SÓ pelo store (``utils/servers``): trava por servidor, ``rev`` +1 a cada escrita e compare-and-set
no MongoDB. Validação e decisões são de ``rules/playlists``. Toda escrita que muda a lista atualiza o embed ocioso dos bots do servidor
em segundo plano (falha só vai para o log). Quem chama decide a permissão (``may_manage``) antes de gravar.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Optional

import disnake

from empiremuse.rules.errors import RuleError
from empiremuse.rules.jukebox_select import SELECT_CAPACITY
from empiremuse.rules.playlists import (
    ImportReport,
    SCOPE_JUKEBOX,
    SCOPES,
    ParsedFile,
    Playlist,
    add_item,
    check_playlist,
    edit_item,
    find_item,
    find_selected,
    from_doc,
    normalize_url,
    move_leading_icons,
    plan_import,
    remove_item,
    select_description,
    sorted_by_order,
    to_doc,
    to_export,
)
from empiremuse.rules.servers import SECTION_PLAYLISTS
from empiremuse.rules.text import clean_legacy_text
from empiremuse.utils.db import DBModel

if TYPE_CHECKING:
    from empiremuse.utils.servers import ServerStore

logger = logging.getLogger(__name__)

SECTIONS = (SECTION_PLAYLISTS,)


_unreadable_reported: dict[
    str, int
] = {}  # servidor -> quantos itens ilegíveis o log já contou (avisa só quando o número muda)


HIDDEN_FIELD = (
    "playlists_hidden"  # itens gravados que a leitura não mostra: ilegíveis ou perdedores de colisão de nome, crus
)


def _stored(doc: dict) -> tuple[tuple[Playlist, ...], list[Any]]:
    """``(playlists legíveis, documentos crus a esconder)`` da lista ``playlists`` gravada. Legível = passa nas regras depois da limpeza de
    texto antigo (``from_doc``) e não repete, no mesmo escopo, o nome (``casefold``) de outra: entre as que a limpeza deixou com o mesmo nome
    fica a de menor ``(order, url)``. As outras e as ilegíveis vão para ``HIDDEN_FIELD`` na próxima gravação (a decisão fica gravada uma vez,
    e a renumeração da que ficou nunca faz a escondida voltar). ``HIDDEN_FIELD`` nunca é lido aqui."""
    raws = doc.get("playlists") or []
    parsed = [(raw, from_doc(raw)) for raw in raws] if isinstance(raws, list) else []
    unreadable = [raw for raw, item in parsed if item is None]
    kept: dict[tuple[str, str], Playlist] = {}
    readable = [(raw, item) for raw, item in parsed if item is not None]
    for raw, item in sorted(readable, key=lambda pair: (pair[1].order, normalize_url(pair[1].url))):
        key = (item.scope, item.name.casefold())
        if key in kept:
            unreadable.append(raw)
        else:
            kept[key] = item
    _report_unreadable(str(doc.get("_id", "")), len(unreadable))
    return sorted_by_order(kept.values()), unreadable


def _report_unreadable(gid: str, count: int) -> None:
    """Só a CONTAGEM, nunca nome nem conteúdo; uma vez por mudança do número, não a cada leitura."""
    if _unreadable_reported.get(gid, 0) == count:
        return
    _unreadable_reported[gid] = count
    if count:
        logger.warning(
            "Servidor [%s]: %d playlists ilegíveis ou repetidas; vão para a lista escondida na próxima gravação",
            gid,
            count,
        )


def _hidden(doc: dict) -> list[Any]:
    raw = doc.get(HIDDEN_FIELD)
    return list(raw) if isinstance(raw, list) else []


def _raw_scope(raw: Any) -> str:
    """O escopo de um item escondido (cru): o gravado se for válido; senão o da Jukebox, como a leitura trata o item sem o campo."""
    scope = raw.get("scope") if isinstance(raw, dict) else None
    return scope if scope in SCOPES else SCOPE_JUKEBOX


_JSON_SCALARS = (str, int, float, bool, type(None))


def _exportable(value: Any) -> Any:
    """O item escondido (cru) para o arquivo de exportação, que nunca falha: chaves e textos limpos (``clean_legacy_text``; um surrogate
    isolado nem vira UTF-8) e o que o JSON não escreve (data do MongoDB, bytes, ``ObjectId``) como ``repr`` limpo."""
    if isinstance(value, dict):
        return _exportable_object(value)
    if isinstance(value, (list, tuple)):
        return [_exportable(item) for item in value]
    return clean_legacy_text(value if isinstance(value, _JSON_SCALARS) else repr(value))


def _exportable_object(value: dict) -> dict[str, Any]:
    """Um objeto escondido com as chaves limpas. Duas chaves que a limpeza deixa iguais (``"a\\u2028b"`` e ``"a b"``) não se sobrescrevem: a
    que vem depois ganha `` (2)``, `` (3)``... e nenhum valor some do arquivo de recuperação."""
    out: dict[str, Any] = {}
    for key, item in value.items():
        name = clean_legacy_text(str(key))
        unique, suffix = name, 2
        while unique in out:
            unique, suffix = f"{name} ({suffix})", suffix + 1
        out[unique] = _exportable(item)
    return out


def _items(doc: dict, scope: str | None = None) -> tuple[Playlist, ...]:
    """As playlists gravadas legíveis (``_stored``), por ``order``; dado gravado ruim nunca levanta.

    ``scope`` filtra por escopo (``None`` = os dois). Cada escopo tem sua própria lista, nome, cota e ordem.
    """
    return tuple(item for item in _stored(doc)[0] if scope is None or item.scope == scope)


def _check_scope(scope: str) -> str:
    if scope not in SCOPES:
        raise ValueError("escopo de playlist desconhecido")
    return scope


def _validated(item: Playlist, scope: str) -> Playlist | RuleError:
    """O item revalidado: nada chega ao banco sem passar pelas regras, venha de onde vier (``icon`` inválido vira ``None``). O escopo é o pedido, nunca o do item."""
    checked = check_playlist(item._asdict(), default_order=item.order)
    return checked if isinstance(checked, RuleError) else checked._replace(order=item.order, scope=scope)


def select_options(
    bot, playlists: tuple[Playlist, ...], limit: int = SELECT_CAPACITY, *, guild_id: Optional[int] = None
) -> list[disnake.SelectOption]:
    """As primeiras ``limit`` playlists por ordem como opções de select (o Discord aceita 25): nome, descrição cortada e o emoji
    (``playlist_emoji``: a capa deste bot, se valer para o ``guild_id``; o ícone da playlist; o da plataforma).

    O ``value`` é o nome; quem trata a escolha o resolve de novo no store, nunca confia no valor recebido.
    """
    from empiremuse.utils.music.playlist_cover_service import playlist_emoji
    from empiremuse.utils.others import music_source_emoji_url  # tarde: utils.others importa muita coisa

    return [
        disnake.SelectOption(
            label=p.name,
            value=p.name,
            description=select_description(p.description) or None,
            emoji=playlist_emoji(bot, guild_id, p, music_source_emoji_url(p.url, bot)[0]),
        )
        for p in playlists[: max(0, min(limit, SELECT_CAPACITY))]
    ]


async def safe_list(bot, gid: int, scope: str = SCOPE_JUKEBOX) -> tuple[Playlist, ...]:
    """As playlists do servidor para EXIBIR (embed ocioso, select, menu): store indisponível ou servidor desconhecido = lista vazia."""
    from empiremuse.utils.servers import (  # tarde: servers cria o ServerPlaylists
        ServerConfigConflict,
        ServerConfigUnavailable,
        UnknownGuild,
    )

    try:
        return await bot.pool.servers.playlists.list(gid, scope=scope)
    except ServerConfigUnavailable, ServerConfigConflict, UnknownGuild:
        return ()


class ServerPlaylists:
    def __init__(self, store: ServerStore) -> None:
        self.store = store
        self._refresh_tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ leitura

    async def snapshot(self, gid: int, scope: str = SCOPE_JUKEBOX) -> tuple[tuple[Playlist, ...], int]:
        """As playlists do ``scope`` por ``order`` e o ``rev`` do documento (um só para os dois escopos; o painel o leva no formulário e o devolve ao gravar)."""
        doc = await self.store.get_sections(gid, *SECTIONS)
        return _items(doc, _check_scope(scope)), int(doc["rev"])

    async def list(self, gid: int, scope: str = SCOPE_JUKEBOX) -> tuple[Playlist, ...]:
        return (await self.snapshot(gid, scope))[0]

    async def ver(self, gid: int) -> int:
        return (await self.snapshot(gid))[1]

    async def find(self, gid: int, name: str, scope: str = SCOPE_JUKEBOX) -> Playlist | None:
        """A playlist do ``scope`` escolhida pelo nome (``casefold``), ou ``None``; ver ``find_selected`` (valor de antes da migração). Nunca acha a do outro escopo."""
        return find_selected(await self.list(gid, scope), name)

    async def export_bytes(self, gid: int, scope: str | None = None) -> bytes:
        """O formato novo (com ``icon`` e ``scope``): ``ensure_ascii=False``, indentação 2. ``scope=None`` exporta os dois.

        Os itens escondidos (gravados antes da regra de texto atual, ilegíveis ou repetidos depois da limpeza) saem à parte em ``hidden``, para o
        admin recuperar à mão: a importação lê só ``playlists`` e os ignora."""
        doc = await self.store.get_sections(gid, *SECTIONS)
        wanted = None if scope is None else _check_scope(scope)
        exported = to_export(_items(doc, wanted))
        hidden = [*_hidden(doc), *_stored(doc)[1]]  # os ainda não movidos (nenhuma gravação desde a leitura) também
        if wanted is not None:
            hidden = [raw for raw in hidden if _raw_scope(raw) == wanted]
        if hidden:
            exported["hidden"] = [_exportable(raw) for raw in hidden]
        return json.dumps(exported, ensure_ascii=False, indent=2).encode("utf-8")

    # ------------------------------------------------------------------ escrita

    async def _write(
        self,
        gid: int,
        scope: str,
        change: Callable[[tuple[Playlist, ...]], tuple[Playlist, ...] | RuleError],
        expected_rev: Optional[int],
        *,
        drop_hidden: bool = False,
    ) -> tuple[Any, tuple[Playlist, ...]]:
        """Roda ``change(lista do escopo) -> nova lista | RuleError`` sob a trava; a lista do outro escopo passa intacta.

        Grava só se a lista do escopo mudou e então atualiza o embed ocioso (só o escopo ``jukebox`` aparece nele). Toda gravação move os itens a
        esconder para ``HIDDEN_FIELD``; só ``drop_hidden`` (o ``clear`` explícito do escopo) apaga os escondidos do escopo.
        """
        _check_scope(scope)
        outcome: dict[str, Any] = {"result": None, "changed": False}

        def apply(doc: dict) -> bool:
            current = _items(doc, scope)
            result = change(current)
            outcome["result"] = result
            if isinstance(result, RuleError):
                return False
            readable, to_hide = _stored(doc)
            hidden = [*_hidden(doc), *to_hide]
            if drop_hidden:
                hidden = [raw for raw in hidden if _raw_scope(raw) != scope]
            if tuple(result) == current and hidden == _hidden(doc) and not to_hide:
                return False
            outcome["changed"] = True
            others = [p for p in readable if p.scope != scope]
            # o que a leitura não mostra (ilegível ou repetido depois da limpeza) sai de ``playlists`` e fica cru em ``HIDDEN_FIELD``: uma
            # gravação nunca o apaga e a leitura nunca o promove de volta
            doc["playlists"] = [to_doc(p) for p in (*others, *(p._replace(scope=scope) for p in result))]
            if hidden:
                doc[HIDDEN_FIELD] = hidden
            else:
                doc.pop(HIDDEN_FIELD, None)
            return True

        written = await self.store.mutate_doc(gid, SECTIONS, apply, expected_rev=expected_rev)
        if outcome["changed"] and scope == SCOPE_JUKEBOX:
            self.refresh_idle(gid)  # só depois de gravar
            covers = getattr(self.store.pool, "playlist_covers", None)
            if covers is not None:
                covers.playlists_changed(gid)  # a capa das criadas, editadas ou importadas, em segundo plano
        result = outcome["result"]
        return result, (() if isinstance(result, RuleError) else _items(written, scope))

    async def add(
        self, gid: int, item: Playlist, expected_rev: Optional[int] = None, scope: str = SCOPE_JUKEBOX
    ) -> Playlist | RuleError:
        checked = _validated(item, _check_scope(scope))
        if isinstance(checked, RuleError):
            return checked
        result, items = await self._write(gid, scope, lambda current: add_item(current, checked), expected_rev)
        return result if isinstance(result, RuleError) else find_item(items, checked.name)  # type: ignore[return-value]

    async def edit(
        self, gid: int, name: str, item: Playlist, expected_rev: Optional[int] = None, scope: str = SCOPE_JUKEBOX
    ) -> Playlist | RuleError:
        checked = _validated(item, _check_scope(scope))
        if isinstance(checked, RuleError):
            return checked
        result, items = await self._write(gid, scope, lambda current: edit_item(current, name, checked), expected_rev)
        return result if isinstance(result, RuleError) else find_item(items, checked.name)  # type: ignore[return-value]

    async def remove(
        self, gid: int, name: str, expected_rev: Optional[int] = None, scope: str = SCOPE_JUKEBOX
    ) -> Playlist | RuleError:
        """Remove a playlist do ``scope`` e devolve a removida."""
        removed: dict[str, Optional[Playlist]] = {}

        def change(current: tuple[Playlist, ...]):
            removed["item"] = find_item(current, name)
            return remove_item(current, name)

        result, _ = await self._write(gid, scope, change, expected_rev)
        return result if isinstance(result, RuleError) else removed["item"]  # type: ignore[return-value]

    async def clear(self, gid: int, expected_rev: Optional[int] = None, scope: str = SCOPE_JUKEBOX) -> int:
        """Apaga todas as do ``scope`` e devolve quantas eram (o chamador exporta antes)."""
        count: dict[str, int] = {}

        def change(current: tuple[Playlist, ...]):
            count["n"] = len(current)
            return ()

        await self._write(
            gid, scope, change, expected_rev, drop_hidden=True
        )  # o apagar explícito leva os escondidos do escopo
        return count["n"]

    async def import_file(
        self, gid: int, parsed: ParsedFile, expected_rev: Optional[int] = None, scope: str = SCOPE_JUKEBOX
    ) -> ImportReport:
        """Só acrescenta ao ``scope`` (nunca altera nem remove; o ``scope`` do arquivo é ignorado). O relatório só existe depois de gravar."""
        report: dict[str, ImportReport] = {}
        incoming = tuple(item._replace(scope=_check_scope(scope)) for item in parsed.items)

        def change(current: tuple[Playlist, ...]):
            planned = plan_import(current, incoming)
            report["value"] = planned
            return (*current, *planned.added)

        await self._write(gid, scope, change, expected_rev)
        planned = report["value"]
        return ImportReport(planned.added, (*parsed.invalid, *planned.skipped))

    # ------------------------------------------------------------------ migração de boot

    async def migrate_icons(self) -> tuple[int, int, tuple[int, ...]]:
        """Uma vez por subida: move o emoji do início do nome para o ``icon`` nas playlists já gravadas (``move_leading_icons``).

        Idempotente (rodar de novo não muda nada). Cada servidor é gravado sob a trava e com ``rev`` +1; um servidor que falha fica
        para a próxima subida. O log só leva contagens, nunca nomes. Devolve ``(servidores, itens, ids dos servidores)`` alterados:
        quem chama atualiza o embed ocioso deles (a gravação direta no store não passa pelo ``refresh_idle``).
        """
        servers = items = failed = 0
        changed: list[int] = []
        for gid in await self.store.stored_ids():
            count = 0

            def apply(doc: dict) -> bool:
                nonlocal count
                moved, count = move_leading_icons(doc.get("playlists") or [])
                if count:
                    doc["playlists"] = moved
                return bool(count)

            try:
                await self.store.mutate_stored(gid, apply)
            except Exception:  # noqa: BLE001 - o servidor fica para a próxima subida; o motivo já foi logado pelo store
                failed += 1
                continue
            if count:
                servers += 1
                items += count
                if gid.isdecimal():  # o id do documento é texto; o painel e os bots usam o inteiro
                    changed.append(int(gid))
        if servers or failed:
            logger.info(
                "Ícones das playlists migrados: %d itens em %d servidores (%d falharam)", items, servers, failed
            )
        return servers, items, tuple(changed)

    # ------------------------------------------------------------------ embed ocioso

    def refresh_idle(self, gid: int) -> None:
        """Atualiza, em segundo plano, o painel da Jukebox (o canal é único: só o bot do painel edita a mensagem)."""
        task = asyncio.get_running_loop().create_task(self._refresh(gid))
        self._refresh_tasks.add(task)
        task.add_done_callback(self._refresh_tasks.discard)

    async def _refresh(self, gid: int) -> None:
        panel = getattr(self.store.pool, "jukebox_panel", None)
        if panel is None:
            return
        try:
            await panel.refresh(gid)
        except Exception as exc:  # noqa: BLE001 - enfeite: a lista já foi gravada
            logger.warning("Painel da Jukebox não atualizado [%s] (%s)", gid, type(exc).__name__)
