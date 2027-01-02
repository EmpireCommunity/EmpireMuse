"""O resultado do ``PlayerControlService`` como resposta da API (contrato do player, I1b e I2): o código do serviço é o da API, e só os
detalhes da lista ``DETAILS`` saem."""

from __future__ import annotations

import math
from typing import Any

from empiremuse.api.errors import BOT_UNAVAILABLE, FORBIDDEN, NOT_FOUND, ApiError
from empiremuse.api.idempotency import Reply
from empiremuse.player.results import Done, Refused, Result, Voted

STATUS: dict[str, int] = {
    **dict.fromkeys(
        (
            "not_in_voice",
            "bot_not_in_server",
            "no_player",
            "nothing_playing",
            "other_call",
            "ambiguous_call",
            "no_voice_permission",
            "call_full",
            "other_bot",
            "track_changed",
            "queue_changed",
            "busy",
            "unchanged",
            "already_voted",
            "queue_full",
            "not_seekable",
            "radio_active",
            "radio_confirm_required",
            "radio_unavailable",
            "no_text_channel",
            "no_free_bot",
            "undo_expired",
        ),
        409,
    ),
    FORBIDDEN: 403,
    NOT_FOUND: 404,  # um pedido que não existe mais ou não é de quem pergunta
    **dict.fromkeys(("out_of_range", "url_refused", "no_results", "engine_unavailable"), 422),
    **dict.fromkeys(("stage_locked", "cooldown"), 429),
    **dict.fromkeys(("node_unavailable", BOT_UNAVAILABLE), 503),
}
DETAILS = ("reason", "track_id", "queue_version", "votes", "needed", "limit")
BUSY_RETRY_S = 1
# a votação de rádio dura até um minuto; e duas abas que repetem a busca trocada cancelariam uma à outra sem fim
NO_RETRY = ("vote_running", "replaced")


def _retry_after(refused: Refused) -> int | None:
    if refused.code == "busy":
        return None if refused.fields.get("reason") in NO_RETRY else BUSY_RETRY_S
    if STATUS.get(refused.code) != 429:
        return None
    return max(1, math.ceil(refused.fields.get("retry_after", 1)))


def refusal(refused: Refused) -> ApiError:
    """A recusa do serviço; um código que a API não conhece é uma falha, nunca um sucesso."""
    status = STATUS.get(refused.code)
    if status is None:
        return ApiError(500, BOT_UNAVAILABLE)
    details = {name: refused.fields[name] for name in DETAILS if name in refused.fields}
    return ApiError(status, refused.code, retry_after=_retry_after(refused), details=details)


def _state(result: Done | Voted, pending: bool) -> dict[str, Any]:
    if pending:
        return {"pending": True}
    return {"track_id": result.track_id, "queue_version": result.queue_version}


def action_reply(op: str, result: Result) -> Reply:
    """``pending``: a música seguinte ainda carrega e o estado novo chega pela conexão ao vivo. A rádio que começou carrega sempre
    depois da resposta; a votação aberta não muda o que toca."""
    if isinstance(result, Refused):
        raise refusal(result)
    if isinstance(result, Voted):
        vote = {"action": result.action, "votes": result.votes, "needed": result.needed}
        return Reply(200, {"result": "voted", "vote": vote, **_state(result, result.pending)})
    body: dict[str, Any] = {"result": "done", **_state(result, result.pending or op == "radio_play")}
    body.update({name: result.fields[name] for name in ("undo", "added", "skipped") if name in result.fields})
    if result.dj_granted:
        body["dj_granted"] = True
    return Reply(200, body)


def enqueue_reply(result: Result) -> Reply:
    if not isinstance(result, Done):
        raise refusal(result) if isinstance(result, Refused) else ApiError(500, BOT_UNAVAILABLE)
    fields = result.fields
    body: dict[str, Any] = {name: fields[name] for name in ("added", "skipped", "placed")}
    # um pedido que espera o DJ não carrega nada: o que carrega é outra música do player
    body["pending"] = result.pending and fields["placed"] != "request"
    if not body["pending"]:
        body["queue_version"] = result.queue_version
    body.update({name: fields[name] for name in ("position", "undo", "request", "cap") if name in fields})
    return Reply(200, body)
