"""As playlists do servidor no player (contrato do player, T-1240 C): a lista da Jukebox e abrir uma, no painel e na Activity.

O servidor é o da Activity ou o da call da pessoa, nunca um do pedido. O link gravado não sai daqui: a tela recebe um id opaco, e o que ela
abre passa pelas mesmas regras, vagas e filtros de "adicionar por URL". O id de outro servidor é o mesmo ``404`` de um que não existe.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Any, Optional

from empiremuse.api.errors import BOT_UNAVAILABLE, SESSION_EXPIRED, ApiError, not_found
from empiremuse.api.handlers_player import PlayerFindHandler
from empiremuse.api.signing import PURPOSE_SERVER_PLAYLISTS, derive_key
from empiremuse.player.call import away_code, in_voice, person_guild
from empiremuse.player.results import Refused
from empiremuse.player.snapshot import plain
from empiremuse.rules.limits import PLAYLIST_DESCRIPTION_MAX, PLAYLIST_NAME_MAX
from empiremuse.rules.player_links import read_player_link
from empiremuse.rules.playlists import Playlist, normalize_url
from empiremuse.utils.servers import ServerConfigConflict, ServerConfigUnavailable, UnknownGuild

ID_LENGTH = 32


class ServerPlaylistsRoute(PlayerFindHandler):
    def guild_id(self) -> Optional[int]:
        """Relido depois de cada espera: quem saiu da call, no painel, não vê mais o servidor dela."""
        actor = self.actor()
        if actor.guild_id is not None:
            return actor.guild_id
        guild_id = person_guild(self.ctx.pool, actor.user_id)
        return guild_id if guild_id is not None and in_voice(self.ctx.pool, guild_id, actor.user_id) else None

    def playlist_id(self, guild_id: int, playlist: Playlist) -> str:
        """Com chave: quem tem um link não descobre pelo id se ele está na lista. O servidor entra na conta."""
        key = derive_key(self.ctx.settings.signing_secret, PURPOSE_SERVER_PLAYLISTS)
        text = f"{guild_id}:{normalize_url(playlist.url)}"
        return hmac.new(key.encode(), text.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()[:ID_LENGTH]

    async def playlists(self, guild_id: Optional[int]) -> tuple[Playlist, ...]:
        """As da Jukebox, na ordem do servidor; nenhuma se a pessoa saiu da call dele durante a leitura."""
        if guild_id is None:
            return ()
        try:
            found = await self.ctx.pool.servers.playlists.list(guild_id)
        except UnknownGuild:
            return ()
        except ServerConfigUnavailable, ServerConfigConflict:
            raise ApiError(503, BOT_UNAVAILABLE) from None
        if not self.session_alive():
            raise ApiError(401, SESSION_EXPIRED)
        return found if self.guild_id() == guild_id else ()


class ServerPlaylistsHandler(ServerPlaylistsRoute):
    """``GET /player/server-playlists``"""

    own_limit = "player_server_playlists"

    async def get(self) -> None:
        guild_id = self.guild_id()
        items = [self._item(guild_id, playlist) for playlist in await self.playlists(guild_id) if guild_id is not None]
        self.write({"items": items})

    def _item(self, guild_id: int, playlist: Playlist) -> dict[str, Any]:
        link = read_player_link(playlist.url)
        return {
            "id": self.playlist_id(guild_id, playlist),
            "name": plain(playlist.name, PLAYLIST_NAME_MAX),
            "description": plain(playlist.description, PLAYLIST_DESCRIPTION_MAX),
            "source": link.source if link is not None else None,
            "icon": playlist.icon,
        }


class ServerPlaylistOpenHandler(ServerPlaylistsRoute):
    """``POST /player/server-playlists/{id}/open``: gasta o mesmo limite de ``POST /player/resolve``."""

    own_limit = "player_resolve"

    async def post(self, wanted: str) -> None:
        guild_id = self.guild_id()
        found = await self.playlists(guild_id)
        url = next((p.url for p in found if guild_id is not None and self.playlist_id(guild_id, p) == wanted), None)
        if url is None:
            raise not_found()
        answer = await self.ctx.player_search.open_saved(self.actor(), url)
        if self.session_alive() and self.guild_id() != guild_id:
            raise not_found()
        if guild_id is not None and not in_voice(self.ctx.pool, guild_id, self.actor().user_id):
            # na Activity o servidor é fixo: quem saiu da call também não recebe a lista
            answer = Refused(away_code(self.ctx.pool, self.actor().guild_id))
        self.answer(answer)  # confere a sessão


def server_playlist_routes() -> list[tuple[str, Any, str]]:
    """(caminho sob o prefixo, handler, caminho do OpenAPI)."""
    return [
        ("/player/server-playlists", ServerPlaylistsHandler, "/player/server-playlists"),
        (
            rf"/player/server-playlists/([0-9a-f]{{{ID_LENGTH}}})/open",
            ServerPlaylistOpenHandler,
            "/player/server-playlists/{id}/open",
        ),
    ]
