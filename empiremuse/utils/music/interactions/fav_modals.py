# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Optional, Union

import disnake

from empiremuse.rules.entries import merge_import, save_entry
from empiremuse.rules.errors import (
    AVATAR_INVALID,
    QUOTA_FULL,
    RuleError,
)
from empiremuse.rules.favorites import check_import_name, name_limit
from empiremuse.rules.integrations import ExternalSave, import_entry as integration_entry, save_external
from empiremuse.rules.limits import (
    FAV_NAME_MAX,
    FAV_NAME_MIN,
    FAV_URL_MAX,
    ITG_TITLE_MAX,
    ITG_URL_MAX,
    PLAYLIST_FILE_MAX_BYTES,
    PLAYLIST_PASTE_MAX,
)
from empiremuse.rules.playlists import ParsedFile, check_attachment, check_paste, parse_file
from empiremuse.rules.spotify_links import USER, parse_link
from empiremuse.rules.text import clean_import_name
from empiremuse.rules.urls import check_url, clean_url
from empiremuse.utils.db import DBModel
from empiremuse.utils.music.audio_sources.deezer import deezer_regex
from empiremuse.utils.music.audio_sources.spotify_profile import MESSAGE_KEYS, Status, profile_reader
from empiremuse.utils.music.converters import fix_characters, md_link
from empiremuse.utils.music.errors import GenericError, error_code_text, log_unexpected_error
from empiremuse.utils.music.user_limits import quota_for
from empiremuse.utils.user_docs import Skip, UserDocChange, change_user_doc
from empiremuse.utils.others import (
    CustomContext,
)

from empiremuse.utils.music.interactions.common import (
    ViewMode,
    logger,
    soundcloud_regex,
    youtube_regex,
)
from empiremuse.utils.music.interactions.favorites_texts import (
    _NO_ROOM_INTEGRATION_TEXT,
    _echo,
    _import_quota_text,
    _invalid_link_text,
    _invalid_name_text,
    _name_error_text,
    _profile_saved,
    _profile_source,
    _retry_text,
    _save_error_text,
    _url_error_text,
    _wait_text,
)


FAV_FILE_FIELD = "json_file"
FAV_TEXT_FIELD = "json_data"


def playlists_error_text(error: RuleError) -> str:
    """O texto do ``/playlists import`` para um arquivo recusado (mesmos limites e mensagens de ``rules/playlists``)."""
    from empiremuse.cogs.server_playlists import error_message  # tarde: o cog importa o resto do bot

    return error_message(error)


async def _erased_meanwhile(view, inter: disnake.ModalInteraction, change: UserDocChange) -> bool:
    """Os dados do membro foram apagados depois do começo do envio (ou ele é velho demais)? Então ``change_user_doc`` não gravou nada e
    ele é avisado. O documento é relido e alterado sob o lock do usuário; cota e consultas externas vêm antes do lock."""
    if not change.erased:
        return False
    await inter.edit_original_message(content=view.tr("erasure.erased_while_saving"))
    return True


def _merge_into(field: str, clean_data: dict, limit: int) -> Callable[[dict], Optional[Skip]]:
    """``change`` de ``change_user_doc``: junta ``clean_data`` à lista ``field`` do documento relido; estouro de cota não grava."""

    def merge(doc: dict) -> Optional[Skip]:
        merged = merge_import(doc[field], clean_data, limit)
        if isinstance(merged, RuleError):
            return Skip(merged)
        doc[field] = merged
        return None

    return merge


class FavModalImport(disnake.ui.Modal):
    """Importar favoritos do membro (anexo ``.json`` ou texto colado, lidos por ``rules/playlists``) ou integrações (JSON colado).

    Favoritos: o arquivo pode ser o exportado por este menu (``{nome: url}``), pelo painel ou pelo ``/playlists export``
    (formato de playlists; só nome e link contam). Os limites por usuário (cota, nome e link) são os de sempre e nada
    aqui toca as playlists do servidor.
    """

    def __init__(self, view):
        self.view = view
        tr = view.tr

        if self.view.mode == ViewMode.fav_manager:
            super().__init__(
                title=tr("fav.import.modal_title"),
                components=[
                    disnake.ui.Label(
                        tr("fav.import.file.label"),
                        disnake.ui.FileUpload(custom_id=FAV_FILE_FIELD, required=False, max_values=1),
                        description=tr("fav.import.file.description", kib=PLAYLIST_FILE_MAX_BYTES // 1024),
                    ),
                    disnake.ui.Label(
                        tr("fav.import.text.label"),
                        disnake.ui.TextInput(
                            style=disnake.TextInputStyle.long,
                            custom_id=FAV_TEXT_FIELD,
                            required=False,
                            max_length=PLAYLIST_PASTE_MAX,
                        ),
                    ),
                ],
            )
            return

        if self.view.mode == ViewMode.integrations_manager:
            super().__init__(
                title=tr("fav.itg.import.modal_title"),
                components=[
                    disnake.ui.TextInput(
                        style=disnake.TextInputStyle.long,
                        label=tr("fav.itg.import.field.label"),
                        custom_id="json_data",
                        min_length=20,
                        required=True,
                    )
                ],
            )
            return

        raise GenericError(tr("fav.mode.unknown", mode=f"{self.view.mode} | {type(self.view.mode)}"))

    async def _reject_rate_limited(self, inter: disnake.ModalInteraction, retry_after: float) -> None:
        await inter.send(_wait_text(self.view.tr, retry_after), ephemeral=True)

    async def callback(self, inter: disnake.ModalInteraction, /) -> None:
        if self.view.mode == ViewMode.fav_manager:
            if await self._import_favorites_file(inter):
                await self._redraw()
            return

        tr = self.view.tr
        try:
            json_data = json.loads(inter.text_values["json_data"])
        except ValueError, RecursionError:
            logger.exception("Importação de favoritos/links/integrações: JSON inválido")
            await inter.send(tr("fav.itg.import.invalid_json"), ephemeral=True)
            return

        if not isinstance(json_data, dict) or not json_data:
            await inter.send(tr("fav.itg.import.not_object"), ephemeral=True)
            return

        if self.view.mode != ViewMode.integrations_manager:
            raise GenericError(tr("fav.mode.unknown", mode=f"{self.view.mode} | {type(self.view.mode)}"))

        if retry_after := self._rate_limited(inter):
            await self._reject_rate_limited(inter, retry_after)
            return

        if not await self._import_integrations(inter, json_data):
            return

        await self._redraw()

    def _rate_limited(self, inter: disnake.ModalInteraction) -> float:
        """Segundos até poder importar de novo (``0`` = pode agora); a chamada já conta esta tentativa."""
        return self.view.bot.get_cog("Music").fav_import_export_cd.get_bucket(inter).update_rate_limit() or 0.0

    async def _redraw(self) -> None:
        if not isinstance(self.view.ctx, CustomContext):
            await self.view.ctx.edit_original_message(content=self.view.build_txt(), view=self.view)
        elif self.view.message:
            await self.view.message.edit(content=self.view.build_txt(), view=self.view)

    # ------------------------------------------------------------------ favoritos (anexo ou texto, por rules/playlists)

    async def _read_favorites_file(self, inter: disnake.ModalInteraction) -> ParsedFile | None:
        """O arquivo lido (anexo ou texto colado), já validado pelas regras das playlists; ``None`` = já respondeu o motivo."""
        tr = self.view.tr
        files = tuple(inter.resolved_values.get(FAV_FILE_FIELD) or ())
        text = inter.text_values.get(FAV_TEXT_FIELD) or ""
        if files and text.strip():
            await inter.send(tr("fav.import.both_sources"), ephemeral=True)
            return None
        if not files and not text.strip():
            await inter.send(tr("fav.import.no_source"), ephemeral=True)
            return None
        if files:
            attachment = files[0]
            refused = check_attachment(attachment.filename, attachment.size)  # antes de baixar
            if refused is not None:
                await inter.send(playlists_error_text(refused), ephemeral=True)
                return None
        else:
            pasted = check_paste(text)
            if isinstance(pasted, RuleError):
                await inter.send(playlists_error_text(pasted), ephemeral=True)
                return None
        if retry_after := self._rate_limited(inter):
            await self._reject_rate_limited(inter, retry_after)
            return None
        await inter.response.defer(ephemeral=True)
        if files:
            try:
                data: str | bytes = await files[0].read()
            except disnake.HTTPException:  # inclui NotFound: o anexo sumiu ou o Discord falhou
                await inter.edit_original_message(tr("fav.import.download_failed"))
                return None
        else:
            data = pasted
        parsed = parse_file(data, max_bytes=PLAYLIST_FILE_MAX_BYTES)
        if isinstance(parsed, RuleError):
            await inter.edit_original_message(playlists_error_text(parsed))
            return None
        if not parsed.items:
            await inter.edit_original_message(tr("fav.import.nothing_valid"))
            return None
        return parsed

    async def _import_favorites_file(self, inter: disnake.ModalInteraction) -> bool:
        read_at = self.view.bot.pool.erasure_tombstones.now()  # antes de qualquer espera: ver ``_erased_meanwhile``
        parsed = await self._read_favorites_file(inter)
        if parsed is None:
            return False

        tr = self.view.tr
        clean_data = {}
        for item in parsed.items:  # só nome e link contam; descrição, gêneros e ícone do arquivo são ignorados
            url = check_url(item.url, self.view.bot.config["USER_FAV_MAX_URL_LENGTH"])
            if isinstance(url, RuleError):
                await inter.edit_original_message(_url_error_text(tr, url))
                return False
            clean_name = check_import_name(item.name, clean_data, self.view.bot.config["USER_FAV_MAX_NAME_LENGTH"])
            if isinstance(clean_name, RuleError):
                await inter.edit_original_message(_name_error_text(tr, clean_name, FAV_NAME_MIN, FAV_NAME_MAX))
                return False
            clean_data[clean_name] = url

        limit = await quota_for(self.view.bot, inter.author, "MAX_USER_FAVS")

        change = await change_user_doc(
            self.view.bot, inter.author.id, _merge_into("fav_links", clean_data, limit), read_at=read_at
        )
        if await _erased_meanwhile(self.view, inter, change):
            return False
        if not change.saved:
            await inter.edit_original_message(_import_quota_text(tr, change.result, "fav"))
            return False
        self.view.data = change.doc  # só depois de todas as checagens: uma recusa não altera a tela

        skipped = tr("fav.import.skipped", count=len(parsed.invalid)) if parsed.invalid else ""
        await inter.edit_original_message(content=tr("fav.import.done") + skipped)

        if (s := len(clean_data)) > 1:
            self.view.log = tr("fav.import.log.many", count=s)
        else:
            name = next(iter(clean_data))
            self.view.log = tr("fav.import.log.one", link=md_link(name, clean_data[name]))

        return True

    async def _import_integrations(self, inter: disnake.ModalInteraction, json_data: dict) -> bool:
        tr = self.view.tr
        clean_data = {}

        for name, value in json_data.items():
            entry = integration_entry(value)

            if isinstance(entry, RuleError):
                text = (
                    _invalid_link_text(tr, entry.value) if entry.code == AVATAR_INVALID else _url_error_text(tr, entry)
                )
                await inter.send(text, ephemeral=True)
                return False

            if (clean_name := clean_import_name(name, 1, ITG_TITLE_MAX, clean_data)) is None:
                await inter.send(_invalid_name_text(tr, name, 1, ITG_TITLE_MAX), ephemeral=True)
                return False

            clean_data[clean_name] = entry

        read_at = self.view.bot.pool.erasure_tombstones.now()  # antes de qualquer espera: ver ``_erased_meanwhile``
        await inter.response.defer(ephemeral=True)

        limit = await quota_for(self.view.bot, inter.author, "MAX_USER_INTEGRATIONS")

        change = await change_user_doc(
            self.view.bot, inter.author.id, _merge_into("integration_links", clean_data, limit), read_at=read_at
        )
        if await _erased_meanwhile(self.view, inter, change):
            return False
        if not change.saved:
            await inter.edit_original_message(_import_quota_text(tr, change.result, "itg"))
            return False
        self.view.data = change.doc  # só depois de todas as checagens: uma recusa não altera a tela

        await inter.edit_original_message(content=tr("fav.itg.import.done"))

        if (s := len(clean_data)) > 1:
            self.view.log = tr("fav.itg.import.log.many", count=s)
        else:
            name = next(iter(clean_data))
            self.view.log = tr("fav.itg.import.log.one", link=md_link(name, clean_data[name]["url"]))

        return True


class FavModalAdd(disnake.ui.Modal):
    def __init__(self, name: Optional[str], url: Optional[str], view):
        self.view = view
        self.name = name
        tr = view.tr

        if self.view.mode == ViewMode.fav_manager:
            super().__init__(
                title=tr("fav.add.modal_title"),
                custom_id="user_fav_edit",
                timeout=180,
                components=[
                    disnake.ui.TextInput(
                        label=tr("fav.add.name.label"),
                        custom_id="user_fav_name",
                        min_length=2,
                        max_length=25,
                        value=name or None,
                    ),
                    disnake.ui.TextInput(
                        label=tr("fav.add.url.label"),
                        custom_id="user_fav_url",
                        min_length=10,
                        max_length=200,
                        value=url or None,
                    ),
                ],
            )
            return

        if self.view.mode == ViewMode.integrations_manager:
            super().__init__(
                title=tr("fav.itg.add.modal_title"),
                custom_id="user_integration_add",
                timeout=180,
                components=[
                    disnake.ui.TextInput(
                        label=tr("fav.add.url.label"),
                        custom_id="user_integration_url",
                        min_length=10,
                        max_length=200,
                        value=url or None,
                    ),
                ],
            )
            return

        raise GenericError(tr("fav.mode.unknown", mode=f"{self.view.mode} | {type(self.view.mode)}"))

    async def callback(self, inter: disnake.ModalInteraction):
        tr = self.view.tr
        if self.view.mode == ViewMode.fav_manager:
            url = inter.text_values["user_fav_url"].strip()

            if (valid_url := clean_url(url, FAV_URL_MAX)) is None:
                await inter.send(
                    embed=disnake.Embed(
                        description=tr("fav.add.no_valid_link", value=_echo(url)), color=disnake.Color.red()
                    ),
                    ephemeral=True,
                )
                return

            read_at = self.view.bot.pool.erasure_tombstones.now()  # antes de qualquer espera: ver ``_erased_meanwhile``
            await inter.response.defer(ephemeral=True)

            name_max = name_limit(self.view.bot.config["USER_FAV_MAX_NAME_LENGTH"])
            limit = await quota_for(self.view.bot, inter.author, "MAX_USER_FAVS")
            new_name = inter.text_values["user_fav_name"]

            def save(doc: dict) -> Optional[Skip]:
                saved = save_entry(
                    doc["fav_links"],
                    self.name,
                    new_name,
                    valid_url,
                    name_min=FAV_NAME_MIN,
                    name_max=name_max,
                    limit=limit,
                )
                if isinstance(saved, RuleError):
                    return Skip(saved)
                doc["fav_links"] = saved
                return None

            change = await change_user_doc(self.view.bot, inter.author.id, save, read_at=read_at)
            if await _erased_meanwhile(self.view, inter, change):
                return
            if not change.saved:
                await inter.edit_original_message(
                    _save_error_text(tr, change.result, FAV_NAME_MIN, name_max, tr("fav.add.name_taken"))
                )
                return
            self.view.data = change.doc  # só depois de todas as checagens: uma recusa não altera a tela

            try:
                me = (inter.guild or self.view.bot.get_guild(inter.guild_id)).me
            except AttributeError:
                me = None

            await inter.edit_original_message(
                embed=disnake.Embed(
                    description=tr("fav.add.saved"),
                    color=self.view.bot.get_color(me),
                )
            )

        elif self.view.mode == ViewMode.integrations_manager:
            if not await self._add_integration(inter):
                return

        if not isinstance(self.view.ctx, CustomContext):
            await self.view.ctx.edit_original_message(content=self.view.build_txt(), view=self.view)
        elif self.view.message:
            await self.view.message.edit(content=self.view.build_txt(), view=self.view)

    async def _add_integration(self, inter: disnake.ModalInteraction) -> bool:
        """Adiciona/edita uma integração a partir do link de um perfil; ``False`` se nada foi gravado."""
        tr = self.view.tr
        read_at = self.view.bot.pool.erasure_tombstones.now()  # antes de qualquer espera: ver ``_erased_meanwhile``
        try:
            await inter.response.defer(ephemeral=True, with_message=True)
        except disnake.HTTPException, disnake.InteractionResponded:
            pass

        typed_url = inter.text_values["user_integration_url"].strip()

        if (url := clean_url(typed_url, ITG_URL_MAX)) is None:
            await inter.edit_original_message(
                embed=disnake.Embed(
                    description=tr("fav.add.no_valid_link", value=_echo(typed_url)), color=disnake.Color.red()
                )
            )
            return False

        if (source := _profile_source(url)) is None:
            await inter.edit_original_message(
                embed=disnake.Embed(
                    description=tr("fav.itg.add.unsupported_link", value=_echo(url)), color=disnake.Color.red()
                )
            )
            return False

        # antes de qualquer consulta externa: o cooldown por membro e a lista cheia com um perfil que ainda não está salvo
        if retry_after := self.view.bot.get_cog("Music").fav_import_export_cd.get_bucket(inter).update_rate_limit():
            await inter.edit_original_message(_retry_text(tr, retry_after))
            return False

        limit = await quota_for(self.view.bot, inter.author, "MAX_USER_INTEGRATIONS")

        # só leitura, para recusar cedo (antes da consulta externa); a decisão que vale é refeita sob o lock, no documento relido
        current = (await self.view.bot.get_global_data(inter.author.id, db_name=DBModel.users))["integration_links"]
        if limit and len(current) >= limit and not _profile_saved(current, url):
            await inter.edit_original_message(tr(_NO_ROOM_INTEGRATION_TEXT))
            return False

        if (data := await self._lookup_profile(inter, url, source)) is None:
            return False

        def save(doc: dict) -> Union[Skip, ExternalSave]:  # ``Skip`` leva o erro da regra
            saved = save_external(
                doc["integration_links"],
                fix_characters(data["title"], 80),
                data.get("url"),
                data.get("avatar"),
                limit=limit,
            )
            if isinstance(saved, RuleError):
                return Skip(saved)
            doc["integration_links"] = saved.entries
            return saved

        change = await change_user_doc(self.view.bot, inter.author.id, save, read_at=read_at)
        if await _erased_meanwhile(self.view, inter, change):
            return False
        if not change.saved:
            await inter.edit_original_message(
                tr(_NO_ROOM_INTEGRATION_TEXT) if change.result.code == QUOTA_FULL else tr("fav.itg.add.service_data")
            )
            return False
        self.view.data = change.doc  # só depois de todas as checagens: uma recusa não altera a tela
        saved = change.result

        try:
            me = (inter.guild or self.view.bot.get_guild(inter.guild_id)).me
        except AttributeError:
            me = None

        await inter.edit_original_message(
            embed=disnake.Embed(
                description=tr("fav.itg.add.saved", link=md_link(saved.name, saved.url)),
                color=self.view.bot.get_color(me),
            ),
            view=None,
        )

        self.view.log = tr("fav.itg.log.added", link=md_link(saved.name, saved.url))

        return True

    async def _lookup_profile(self, inter: disnake.ModalInteraction, url: str, source: str) -> Optional[dict]:
        """Consulta o perfil no Spotify, Deezer ou yt-dlp (``source``); ``None`` (com a mensagem já enviada) se falhar."""
        if source == "spotify":
            return await self._lookup_spotify(inter, url)

        if source == "deezer":
            return await self._lookup_deezer(inter, url)

        return await self._lookup_ytdl(inter, url, source)

    async def _lookup_spotify(self, inter: disnake.ModalInteraction, url: str) -> Optional[dict]:
        tr = self.view.tr
        if not self.view.bot.spotify:
            await inter.edit_original_message(
                embed=disnake.Embed(
                    description=tr("fav.itg.spotify.unavailable"),
                    color=disnake.Color.red(),
                )
            )
            return None

        link = parse_link(url)
        if link is None or link.kind != USER:
            await inter.edit_original_message(
                embed=disnake.Embed(
                    description=tr("fav.itg.spotify.profile_link", value=_echo(url)),
                    color=disnake.Color.red(),
                )
            )
            return None

        try:
            profile = await profile_reader(self.view.bot.config["COVER_HOSTS"]).read(link.id, inter.author.id)
        except Exception as e:  # falha do Spotify não chega aqui (é ``unavailable``); o detalhe só vai para o log
            code = log_unexpected_error(logger, e, "integration: profile lookup (spotify)")
            await self._profile_error(inter, code)
            return None

        if profile.status is not Status.LISTED:
            await inter.edit_original_message(
                embed=disnake.Embed(
                    description=tr(MESSAGE_KEYS[profile.status]),
                    color=self.view.bot.get_color(),
                )
            )
            return None

        return {"title": f"[SP]: {profile.name[:90]}", "url": link.url, "avatar": profile.avatar}

    async def _lookup_deezer(self, inter: disnake.ModalInteraction, url: str) -> Optional[dict]:
        tr = self.view.tr
        url_type, url_id = deezer_regex.match(url).groups()[-2:]

        if url_type != "profile":
            await inter.edit_original_message(
                embed=disnake.Embed(
                    description=tr("fav.itg.deezer.profile_link", value=_echo(url)),
                    color=disnake.Color.red(),
                )
            )
            return None

        try:
            result = await self.view.bot.deezer.get_user_info(int(url_id))
            return {"title": f"[DZ]: {result['name'][:90]}", "url": result["link"], "avatar": result["picture"]}
        except Exception as e:  # inclui resposta sem name/link/picture ou que não é um dict (ex.: erro da API)
            code = log_unexpected_error(logger, e, "integration: profile lookup (deezer)")
            await self._profile_error(inter, code)
            return None

    async def _lookup_ytdl(self, inter: disnake.ModalInteraction, url: str, source: str) -> Optional[dict]:
        tr = self.view.tr
        if source == "youtube":
            base_url, label = f"{youtube_regex.search(url).group(0)}/playlists", "[YT]:"
        else:
            base_url, label = f"https://soundcloud.com/{soundcloud_regex.search(url).group(1)}/sets", "[SC]:"

        loop = self.view.bot.loop or asyncio.get_running_loop()

        try:
            info = await loop.run_in_executor(
                None, lambda: self.view.bot.pool.ytdl.extract_info(base_url, download=False)
            )
        except Exception as e:
            code = log_unexpected_error(logger, e, "integration: URL read with yt-dlp")
            await inter.edit_original_message(tr("fav.itg.ytdl.error") + error_code_text(code, tr))
            return None

        if not info:
            msg = tr("fav.itg.ytdl.not_found", value=_echo(url))

            if label == "[YT]:":
                msg += tr("fav.itg.ytdl.at_hint")

            await inter.edit_original_message(embed=disnake.Embed(description=msg, color=disnake.Color.red()))
            return None

        if not info["entries"]:
            await inter.edit_original_message(
                embed=disnake.Embed(
                    description=tr("fav.itg.ytdl.no_public_playlists"),
                    color=disnake.Color.red(),
                )
            )
            return None

        return {"title": f"{label} {info['title']}", "url": info["original_url"]}

    async def _profile_error(self, inter: disnake.ModalInteraction, error_code: str = "") -> None:
        await inter.edit_original_message(
            embed=disnake.Embed(
                description=self.view.tr("fav.itg.profile_error") + error_code_text(error_code, self.view.tr),
                color=self.view.bot.get_color(),
            )
        )
