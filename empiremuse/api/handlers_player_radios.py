"""``GET /player/radios``: a prateleira "Rádios ao vivo" da tela Início, no painel e na Activity."""

from __future__ import annotations

import re
from typing import Any, Optional

from empiremuse.api.base import AUTH_SESSION, ApiHandler
from empiremuse.api.errors import BOT_UNAVAILABLE, SESSION_EXPIRED, ApiError, not_found, validation_failed
from empiremuse.api.radio_base import radio_endpoint
from empiremuse.api.session_kinds import PANEL_AND_ACTIVITY
from empiremuse.panel.authz import ready_bots_with_guild
from empiremuse.panel.member_authz import MemberAccessDenied, MemberLookupUnavailable
from empiremuse.player.call import person_guild
from empiremuse.player.radio_shelf import country_of, live_shelf
from empiremuse.player.results import Actor

_GUILD_ID = re.compile(r"[0-9]{1,20}", re.ASCII)


class PlayerRadiosHandler(ApiHandler):
    """O servidor é o da Activity ou o da call da pessoa; fora de uma call no painel, o ``guild_id`` pedido, só se ela é membro dele."""

    auth = AUTH_SESSION
    session_kinds = PANEL_AND_ACTIVITY
    own_limit = "player_radios"

    @radio_endpoint
    async def get(self) -> None:
        hub = getattr(self.ctx.pool, "radio", None)
        if hub is None:
            raise ApiError(503, BOT_UNAVAILABLE)
        asked = self._asked_guild()
        user_id = int(self.session.user.id)
        guild_id = await self._guild(user_id, asked)
        guild = None
        if guild_id is not None and (present := ready_bots_with_guild(self.ctx.pool, guild_id)):
            guild = present[0][1]
        live = await live_shelf(hub, guild_id, user_id, country_of(getattr(guild, "preferred_locale", None)))
        place = self.session.place
        actor = Actor(user_id, "panel") if place is None else Actor(user_id, "activity", place.guild_id)
        play, reason = await self.ctx.pool.player_control.radio_access(actor)
        if not self.session_alive():
            raise ApiError(401, SESSION_EXPIRED)
        self.write({"live": live, "play": play, "reason": reason})

    def _asked_guild(self) -> Optional[str]:
        values = self.get_query_arguments("guild_id", strip=False)
        if not values:
            return None
        if len(values) != 1 or not _GUILD_ID.fullmatch(values[0]):
            raise validation_failed("guild_id")
        return values[0]

    async def _guild(self, user_id: int, asked: Optional[str]) -> Optional[int]:
        place = self.session.place
        if place is not None:  # a sessão da Activity só vale no servidor dela
            if asked is not None and int(asked) != place.guild_id:
                raise not_found()
            return place.guild_id
        if (seen := person_guild(self.ctx.pool, user_id)) is not None:
            return seen
        if asked is None:
            return None
        try:
            await self.ctx.member_authorizer.authorize(self.session, asked, fresh=False)
        except MemberAccessDenied:
            raise not_found() from None
        except MemberLookupUnavailable:
            raise ApiError(503, BOT_UNAVAILABLE) from None
        return int(asked)


def player_radio_routes() -> list[tuple[str, Any, str]]:
    """(caminho sob o prefixo, handler, caminho do OpenAPI)."""
    return [("/player/radios", PlayerRadiosHandler, "/player/radios")]
