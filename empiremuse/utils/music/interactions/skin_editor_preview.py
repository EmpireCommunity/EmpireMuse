# -*- coding: utf-8 -*-
"""A prévia do editor de skin personalizada (``/custom_skin``).

- **Call privada:** a mensagem do editor é pública no canal, então numa call privada (ou sem call conhecida, a regra de
  todas as skins) a prévia não usa o player de verdade. Com a visão mascarada (``private_call.PrivateCallView``) ela mostra
  o player sem faixa, capa, quem pediu nem fila; sem essa visão, os dados de exemplo (``player=None``). Vale em qualquer
  canal, inclusive no chat de texto da própria call: a prévia não segue ``jukebox_panel.player_hides_details``; a regra é ``player_call_is_private``.
"""

from __future__ import annotations

from typing import Any

import disnake

from empiremuse.utils.jukebox_panel import player_call_is_private, warn_rule_failed
from empiremuse.utils.music.errors import error_code_text, log_unexpected_error
from empiremuse.utils.music.private_call import PrivateCallView
from empiremuse.utils.music.skin_utils import skin_converter
from empiremuse.utils.others import (
    CustomContext,
)
from empiremuse.utils.music.interactions.common import (
    logger,
)


def preview_player(player: Any) -> Any:
    """O player que a prévia pode mostrar: o próprio numa call pública; numa privada, a visão mascarada ou nenhum."""
    if player is None:
        return None
    try:
        if not player_call_is_private(player):
            return player
        return PrivateCallView(player)
    except Exception as error:  # noqa: BLE001 - sem saber se a call é privada, os dados de exemplo (falha fechada)
        warn_rule_failed(
            error, player
        )  # o mesmo aviso limitado da regra: no máximo 1 por minuto por servidor, só o tipo do erro
        return None


class SkinEditorPreviewMixin:
    """Pré-visualização da skin: converte os placeholders e atualiza a mensagem do editor."""

    def build_embeds(self) -> dict:
        player = None
        for b in self.bot.pool.get_all_bots():
            try:
                player = b.music.players[self.ctx.guild_id]
                break
            except KeyError:
                continue

        data = skin_converter(self.message_data, guild=self.guild, ctx=self.ctx, player=preview_player(player))
        return {"content": data.get("content", ""), "embeds": data.get("embeds", [])}

    async def embed_select_callback(self, inter: disnake.MessageInteraction):
        self.ctx = inter
        self.embed_index = int(inter.values[0][11:])
        await inter.response.defer()

    async def embed_value_select_callback(self, inter: disnake.MessageInteraction):
        self.ctx = inter
        self.embed_field_index = int(inter.values[0][17:])
        await inter.response.defer()

    async def update_message(self, inter: disnake.MessageInteraction):
        self.ctx = inter
        try:
            if isinstance(self.ctx, CustomContext):
                await inter.response.edit_message(view=self, **self.build_embeds())
            elif not inter.response.is_done():
                await inter.response.edit_message(view=self, **self.build_embeds())
            else:
                await inter.edit_original_message(view=self, **self.build_embeds())
        except Exception as e:
            code = log_unexpected_error(logger, e, "skin_editor.update_message")
            await inter.send(self.tr("skin_editor.preview.error") + error_code_text(code, self.tr), ephemeral=True)
