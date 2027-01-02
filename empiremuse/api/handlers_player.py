"""Rotas do player (contrato do player, I2). A pessoa é a da sessão e a call é a em que os gateways a veem: nenhum id vem do cliente."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
from collections.abc import Awaitable, Callable, Collection
from dataclasses import asdict, replace
from typing import Any, Optional

from PIL import Image

from empiremuse.api.base import AUTH_SESSION, ApiHandler
from empiremuse.api.data import IDEMPOTENCY_HEADER, DataHandler
from empiremuse.api.errors import BOT_UNAVAILABLE, SESSION_EXPIRED, ApiError, not_found, validation_failed
from empiremuse.api.idempotency import Reply
from empiremuse.api.live import detached_fields, detached_reason
from empiremuse.api.player_results import action_reply, enqueue_reply, refusal
from empiremuse.api.session_kinds import PANEL_AND_ACTIVITY
from empiremuse.api.stream import PlayerStreamHandler
from empiremuse.api.writes_player import (
    Placement,
    parse_action,
    parse_decision,
    parse_enqueue,
    parse_resolve,
    parse_search,
)
from empiremuse.panel.sessions import Session
from empiremuse.player.call import call_songs, look, others_in_queue, read_guild_data, resolve_call
from empiremuse.player.results import Actor, Done, Refused, Result
from empiremuse.player.saved import saved_cover
from empiremuse.player.snapshot import clock_section, common_sections, cover_link, me_section, queue_section, read_scene
from empiremuse.rules.radio_stations import valid_uuid
from empiremuse.rules.search_engines import LABELS
from empiremuse.utils.music.player_covers import SIDES
from empiremuse.utils.user_playlists import COVER_FIELDS, PlaylistNotFound, PlaylistsUnavailable

logger = logging.getLogger(__name__)

COVER_SIZES = {str(side): side for side in SIDES}
COVER_CACHE = "private, max-age=86400"
_OFFSET = re.compile(r"[0-9]{1,5}", re.ASCII)


def _webp(png: bytes) -> bytes:
    out = io.BytesIO()
    with Image.open(io.BytesIO(png), formats=["PNG"]) as image:
        image.save(out, "WEBP")
    return out.getvalue()


def actor_of(session: Session) -> Actor:
    user_id, place = int(session.user.id), session.place
    return Actor(user_id, "panel") if place is None else Actor(user_id, "activity", place.guild_id)


class PlayerHandler(ApiHandler):
    """``GET /player``: o player da call da pessoa agora; ``offset`` pede outra página da fila."""

    auth = AUTH_SESSION
    session_kinds = PANEL_AND_ACTIVITY
    own_limit = "player_read"

    async def get(self) -> None:
        offsets = self.get_query_arguments("offset", strip=False) or ["0"]
        if len(offsets) != 1 or not _OFFSET.fullmatch(offsets[0]):
            raise validation_failed("offset")
        session, pool = self.session, self.ctx.pool
        user_id = int(session.user.id)
        call = resolve_call(pool, user_id, session.place.guild_id if session.place is not None else None)
        if isinstance(call, str):
            self._detached(detached_reason(call))
            return
        try:
            guild_data = await read_guild_data(call.bot, call.guild_id)
        except TimeoutError:
            raise ApiError(503, BOT_UNAVAILABLE) from None  # banco lento: o painel tenta de novo
        # daqui até a resposta não há ``await``: a sessão e a call conferidas agora valem para o que sai
        if not self.session_alive():
            raise ApiError(401, SESSION_EXPIRED)
        scene, place = read_scene(call, guild_data), look(call, user_id)
        if scene is None or isinstance(place, str):
            self._detached(detached_reason(place if isinstance(place, str) else "bot_unavailable", call, user_id))
            return
        now_ms = int(self.ctx.wall_clock() * 1000)
        self.write(
            {
                "epoch": str(call.player.queue.epoch),
                "seq": 0,
                "server_ms": now_ms,
                **common_sections(pool, scene),
                "clock": clock_section(call.player, now_ms),
                "queue": queue_section(scene, int(offsets[0])),
                "me": me_section(scene, place.member, others_in_queue=others_in_queue(call.player, user_id)),
            }
        )

    def _detached(self, reason: str) -> None:
        self.write({"state": "detached", "reason": reason, **detached_fields(self.ctx, actor_of(self.session))})


class PlayerWriteHandler(DataHandler):
    """Uma escrita do player: só chama o serviço, que decide, e traduz o resultado."""

    session_kinds = PANEL_AND_ACTIVITY

    def actor(self) -> Actor:
        """Quem age, só da sessão. Na Activity o servidor é o dela; no painel decide a voz que os gateways veem."""
        return actor_of(self.session)

    @property
    def scope(self) -> str:
        """O servidor da Activity na impressão da ``Idempotency-Key``. O painel não tem um: a repetição do clique é o mesmo pedido, mesmo se
        a pessoa trocou de call."""
        return str(self.actor().guild_id or "")

    def require_idempotency_key(self) -> None:
        """Para o que põe música na fila: sem a chave, um pedido repetido a poria duas vezes."""
        if IDEMPOTENCY_HEADER not in self.request.headers:
            raise validation_failed("idempotency_key")

    def playing(self, track_ids: Collection[str]) -> dict[str, Any]:
        """Destas músicas, as que estão agora na call da pessoa, por id."""
        actor = self.actor()
        return call_songs(self.ctx.pool, actor.user_id, actor.guild_id, track_ids)

    async def run_enqueue(self, body: Any, add: Callable[[list[bool]], Awaitable[Result]]) -> None:
        """Um pedido que põe música na fila. ``add`` recebe o ``touched`` do ``put_in_queue``: o que parou com a fila mudada não é feito
        de novo pela mesma chave."""
        touched: list[bool] = []  # a última diz se a fila ainda tem o que este pedido pôs

        async def work() -> Reply:
            return enqueue_reply(await add(touched))

        await self.run_write(body, work, scope=self.scope, wrote=lambda: touched[-1:] == [True])

    async def put_in_queue(self, actor: Actor, tracks: list[Any], placement: Placement, touched: list[bool]) -> Result:
        """Pela porta única (``enqueue``), que decide tudo. ``touched`` recebe o que o ``on_write`` do serviço diz."""
        entered: list[Done] = []

        async def on_queue(_player: Any, result: Done) -> None:
            entered.append(result)

        try:
            result: Result = await self.ctx.pool.player_control.enqueue(
                actor, tracks, **asdict(placement), announce=on_queue, on_write=touched.append
            )
        except Exception as error:
            if not entered:
                raise
            # a música já está na fila (ou o pedido, com o DJ), com o bot na call: um erro aqui convidaria a pedir de novo
            logger.error("A música entrou na fila, mas o bot falhou ao começar (%s)", type(error).__name__)
            return replace(entered[0], track_id=None, queue_version=None, pending=True)
        if isinstance(result, Refused) and result.fields.get("reason") == "join_failed" and touched[-1:] == [True]:
            # o bot caiu, mas uma música do pedido já tocou ou outra pessoa a tirou: a recusa também convidaria a pedir de novo.
            # O desfazer não vai na resposta: a troca da fila já foi desfeita
            fields = {name: value for name, value in entered[0].fields.items() if name != "undo"}
            return replace(entered[0], track_id=None, queue_version=None, fields=fields, pending=True)
        return result


class PlayerActionsHandler(PlayerWriteHandler):
    """``POST /player/actions``: uma ação do player, um esquema por ``op``."""

    own_limit = "player_actions"

    async def post(self) -> None:
        body = self.json_body()
        op, args = parse_action(body)
        if op == "radio_play":
            self._spend(self.ctx.limits.player_radio, self.session.user.id)

        async def work() -> Reply:
            operation = getattr(self.ctx.pool.player_control, op)
            try:
                result = await operation(self.actor(), **args)
            except Exception as error:
                if op != "radio_play":
                    raise
                logger.error("A rádio do player não começou (%s)", type(error).__name__)
                result = Refused(BOT_UNAVAILABLE)  # nada ficou guardado: a pessoa pode pedir de novo
            return action_reply(op, result)

        # uma ação que parou no meio pode ter valido: repetir pularia duas músicas
        await self.run_write(body, work, scope=self.scope, wrote=lambda: True)


class PlayerQueueHandler(PlayerWriteHandler):
    """``POST /player/queue``: põe na fila músicas que a pessoa achou pela busca ou por link."""

    own_limit = "player_queue"

    async def post(self) -> None:
        body = self.json_body()
        order = parse_enqueue(body)
        self.require_idempotency_key()

        async def add(touched: list[bool]) -> Result:
            actor = self.actor()
            tracks = self.ctx.player_refs.take(actor.user_id, order.refs)
            if tracks is None:
                raise not_found()
            return await self.put_in_queue(actor, tracks, order.placement, touched)

        await self.run_enqueue(body, add)


class PlayerRequestHandler(PlayerWriteHandler):
    """``POST /player/requests/{id}``: o DJ aceita ou recusa um pedido; quem o fez só o retira (``approve: false``)."""

    own_limit = "player_actions"

    async def post(self, request_id: str) -> None:
        body = self.json_body()
        approve = parse_decision(body)

        async def work() -> Reply:
            decided = await self.ctx.pool.player_control.request_decide(self.actor(), request_id, approve)
            return action_reply("request_decide", decided)

        await self.run_write(body, work, scope=self.scope)


class PlayerEnginesHandler(PlayerWriteHandler):
    """``GET /player/engines``: os motores de busca que atendem a call da pessoa agora."""

    own_limit = "player_engines"

    async def get(self) -> None:
        engines = self.ctx.player_search.engines(self.actor())
        if isinstance(engines, Refused):
            raise refusal(engines)
        self.set_header("Content-Type", "application/json; charset=UTF-8")  # o Tornado não escreve uma lista sozinho
        self.write(json.dumps([{"id": engine, "label": LABELS[engine]} for engine in engines], ensure_ascii=False))


class PlayerFindHandler(PlayerWriteHandler):
    def answer(self, found: dict[str, Any] | Refused) -> None:
        if not self.session_alive():  # a sessão acabou enquanto o nó respondia
            raise ApiError(401, SESSION_EXPIRED)
        if isinstance(found, Refused):
            raise refusal(found)
        self.write(found)


class PlayerSearchHandler(PlayerFindHandler):
    """``POST /player/search``: no corpo, para o texto não ficar nos registros de acesso de quem está no caminho."""

    own_limit = "player_search"

    async def post(self) -> None:
        wanted = parse_search(self.json_body())
        self.answer(await self.ctx.player_search.search(self.actor(), wanted.text, wanted.engines))


class PlayerResolveHandler(PlayerFindHandler):
    """``POST /player/resolve``: a faixa ou a lista de um link."""

    own_limit = "player_resolve"

    async def post(self) -> None:
        url = parse_resolve(self.json_body())
        self.answer(await self.ctx.player_search.resolve(self.actor(), url))


class PlayerCoverHandler(PlayerWriteHandler):
    """``GET /player/covers/{kind}/{id}``: a capa de uma música da call da pessoa ou de um pedido que ela vê (``t``), de um ``ref`` dela
    (``r``) ou de uma música de uma playlist dela (``p``). Todo o resto é o mesmo ``404``, para ninguém descobrir por aqui o que toca em
    outra call."""

    own_limit = "player_covers"

    async def get(self, kind: str, ident: str) -> None:
        sizes = self.get_query_arguments("s", strip=False)
        if len(sizes) != 1 or sizes[0] not in COVER_SIZES:
            raise validation_failed("s")
        if kind == "s":
            await self._station_logo(ident)
            return
        if kind == "p":
            link = await self._saved(ident)
        else:
            link = self._found(kind, ident)
            if link is None and kind == "t":
                track = await self.ctx.pool.player_control.requested_track(self.actor(), ident)
                link = cover_link(track) if track is not None else None
        if link is None:
            self.ctx.player_covers.not_found(kind)
            raise not_found()
        cover = await self.ctx.player_covers.webp(link, COVER_SIZES[sizes[0]], int(self.session.user.id))
        if not self.session_alive():
            raise ApiError(401, SESSION_EXPIRED)
        if cover.pending:
            raise refusal(Refused("busy", {"reason": "loading"}))
        if cover.webp is None:
            raise not_found()
        self.set_header("Content-Type", "image/webp")
        self.set_header("Cache-Control", COVER_CACHE)
        self.finish(cover.webp)

    async def _station_logo(self, uuid: str) -> None:
        """O logo de uma estação do diretório (``s/<uuid>``): o PNG que o ``LogoService`` já baixou e conferiu, em WEBP. Só de estação que o
        diretório já mostrou a este bot; nunca há um endereço no pedido."""
        hub = getattr(self.ctx.pool, "radio", None)
        found = await hub.directory.logo_png(uuid) if hub is not None and valid_uuid(uuid) else None
        if not self.session_alive():
            raise ApiError(401, SESSION_EXPIRED)
        if found is not None and found.transient:
            raise refusal(Refused("busy", {"reason": "loading"}))
        if found is None or found.png is None:
            raise not_found()
        webp = await asyncio.to_thread(_webp, found.png)
        self.set_header("Content-Type", "image/webp")
        self.set_header("Cache-Control", COVER_CACHE)
        self.finish(webp)

    async def _saved(self, ident: str) -> Optional[str]:
        """A capa de ``<playlist>.<música>``, só da dona da playlist."""
        playlists, (playlist_id, _, item_id) = self.ctx.playlists, ident.partition(".")
        if playlists is None:
            return None
        try:
            playlist = await playlists.get(int(self.session.user.id), playlist_id, projection=COVER_FIELDS)
        except PlaylistNotFound:
            return None
        except PlaylistsUnavailable:
            raise ApiError(503, BOT_UNAVAILABLE) from None
        return next((saved_cover(item) for item in playlist.items if item.item_id == item_id), None)

    def _found(self, kind: str, ident: str) -> Optional[str]:
        """A capa de uma música da call, de uma que a pessoa achou ou de uma que ela tirou de uma playlist."""
        user_id = int(self.session.user.id)
        if kind == "r" and (removed := self.ctx.player_refs.undo(user_id, ident)) is not None:
            return saved_cover(removed)
        track = self.ctx.player_refs.get(user_id, ident) if kind == "r" else None
        if kind == "t":
            track = self.playing({ident}).get(ident)
        return cover_link(track) if track is not None else None


def player_routes() -> list[tuple[str, Any, str]]:
    """(caminho sob o prefixo, handler, caminho do OpenAPI)."""
    return [
        ("/player", PlayerHandler, "/player"),
        ("/player/stream", PlayerStreamHandler, "/player/stream"),
        ("/player/actions", PlayerActionsHandler, "/player/actions"),
        ("/player/queue", PlayerQueueHandler, "/player/queue"),
        ("/player/requests/([A-Za-z0-9_-]{1,64})", PlayerRequestHandler, "/player/requests/{id}"),
        ("/player/engines", PlayerEnginesHandler, "/player/engines"),
        ("/player/search", PlayerSearchHandler, "/player/search"),
        ("/player/resolve", PlayerResolveHandler, "/player/resolve"),
        ("/player/covers/([a-z])/([A-Za-z0-9_.-]{1,64})", PlayerCoverHandler, "/player/covers/{kind}/{id}"),
    ]
