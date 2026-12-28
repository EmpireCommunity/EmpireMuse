"""``POST /activity/sessions``: abre a sessão de quem está na Activity (contrato do player, núcleos 7 e 8b).

Ordem: formato, limite próprio, a instância existe, troca do ``code``, a pessoa está na instância. Toda falha destas é o mesmo
``activity_refused``. Só depois vêm o servidor e o banimento. O token do Discord sai da memória e não é revogado: revogar encerraria a
autorização da pessoa, que consentiria de novo a cada abertura. O ``code``, o token e o ``instance_id`` nunca vão ao log.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from empiremuse.api.activity_instances import ActivityInstances, InstanceUnavailable
from empiremuse.api.base import AUTH_KEY, REQUEST_ID_HEADER, ApiHandler
from empiremuse.api.errors import (
    ACTIVITY_NO_SERVER,
    ACTIVITY_REFUSED,
    BOT_UNAVAILABLE,
    DISCORD_UNAVAILABLE,
    FORBIDDEN,
    ApiError,
    not_found,
    validation_failed,
)
from empiremuse.api.handlers import CODE_MAX_LENGTH, user_payload
from empiremuse.panel.oauth import DiscordOAuthClient, DiscordOAuthError, parse_user
from empiremuse.panel.sessions import ActivityPlace, PanelUser, sessions_available
from empiremuse.utils.user_ban import user_bans_of

logger = logging.getLogger(__name__)

_INSTANCE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}", re.ASCII)
_USER_ID = re.compile(r"[0-9]{1,20}", re.ASCII)
_CODE_REFUSED = 400  # código inválido, já usado ou vencido


def _matches(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def parse_opening(body: dict[str, Any]) -> tuple[str, str, Optional[str], bool]:
    """``(code, instance_id, signed_user, renewal)``; qualquer outro campo é ignorado."""
    code, instance_id, renewal = body.get("code"), body.get("instance_id"), body.get("renewal", False)
    checks = {
        "code": isinstance(code, str) and 0 < len(code) <= CODE_MAX_LENGTH and code.isascii(),
        "instance_id": _matches(_INSTANCE_ID, instance_id),
        "signed_user": "signed_user" not in body or _matches(_USER_ID, body["signed_user"]),
        "renewal": isinstance(renewal, bool),
    }
    if invalid := [name for name, valid in checks.items() if not valid]:
        raise validation_failed(*invalid)
    return str(code), str(instance_id), body.get("signed_user"), renewal


class ActivitySessionsHandler(ApiHandler):
    auth = AUTH_KEY

    def prepare(self) -> None:
        """Só a chave: o balde dela é o do painel inteiro, e uma enxurrada de aberturas não pode gastá-lo."""
        self.set_header(REQUEST_ID_HEADER, self.request_id)
        self.key_fingerprint = self._authenticate_key()

    async def post(self) -> None:
        code, instance_id, signed_user, renewal = parse_opening(self.json_body())
        activity, oauth = self._ready()
        self._spend_opening(activity, instance_id, signed=signed_user is not None)
        try:
            if not await activity.exists(instance_id):
                raise self._refused(activity, "instance")
            user = await self._read_user(activity, oauth, code)
            if signed_user is not None and signed_user != user.id:
                raise self._refused(activity, "signed_user")
            instance = await activity.find(instance_id, user.id)
        except InstanceUnavailable:
            raise ApiError(502, DISCORD_UNAVAILABLE) from None
        # daqui até criar a sessão não há ``await``: o que se confere agora vale na hora de gravar
        if instance is None:
            raise self._refused(activity, "not_there")
        if instance.guild_id is None:
            raise ApiError(403, ACTIVITY_NO_SERVER)
        self._check_sessions()
        bans = user_bans_of(self.ctx.pool)
        if bans is not None and bans.is_blocked(user.id):
            raise ApiError(403, FORBIDDEN)
        store = self.ctx.activity_store
        token = store.create(user, ActivityPlace(instance.guild_id, instance_id), self.key_fingerprint)
        session = store.get_api(token, self.key_fingerprint)
        self.set_status(201)
        self.write(
            {"token": token, "expires_at": self.ctx.iso_at(store.expires_at(session)), "user": user_payload(user)}
        )

        self.finish()
        if not renewal:  # a renovação da sessão não traz de volta o bot que alguém tirou
            self.ctx.pool.player_control.open_activity(instance.guild_id, int(user.id))

    def _check_sessions(self) -> None:
        if not sessions_available(self.ctx.store, user_bans_of(self.ctx.pool)):
            raise ApiError(503, BOT_UNAVAILABLE)

    def _ready(self) -> tuple[ActivityInstances, DiscordOAuthClient]:
        self._check_sessions()
        activity, oauth = self.ctx.activity, self.ctx.oauth_provider()
        assert activity is not None  # sem ela a rota não existe
        ours = activity.is_ours(oauth.client_id) if oauth is not None else None
        if oauth is None or ours is None:
            raise ApiError(503, BOT_UNAVAILABLE)
        if not ours:
            raise not_found()  # como se a opção estivesse desligada
        return activity, oauth

    def _spend_opening(self, activity: ActivityInstances, instance_id: str, *, signed: bool) -> None:
        """Sem a assinatura do proxy qualquer um chega aqui: as instâncias inventadas dividem um balde e nunca gastam o das conhecidas."""
        limits = self.ctx.limits
        if signed:
            self._spend(limits.activity_signed, "all")
            return
        if not activity.is_known(instance_id):
            self._spend(limits.activity_lookups, "all")
        self._spend(limits.activity_instance, instance_id)

    async def _read_user(self, activity: ActivityInstances, oauth: DiscordOAuthClient, code: str) -> PanelUser:
        async with self.ctx.limits.activity_exchanges.turn():
            try:
                access_token = await oauth.exchange_activity_code(code)
            except DiscordOAuthError as error:
                if error.status == _CODE_REFUSED:
                    raise self._refused(activity, "code") from None
                logger.error("Activity: falha na troca do código com o Discord: %s", error)
                raise ApiError(502, DISCORD_UNAVAILABLE) from None
            try:
                return parse_user(await oauth.fetch_user(access_token))
            except DiscordOAuthError as error:
                logger.warning("Activity: falha ao ler a pessoa no Discord: %s", error)
                raise ApiError(502, DISCORD_UNAVAILABLE) from None

    @staticmethod
    def _refused(activity: ActivityInstances, reason: str) -> ApiError:
        activity.note_refusal(reason)
        return ApiError(403, ACTIVITY_REFUSED)


def activity_routes() -> list[tuple[str, Any, str]]:
    """(caminho sob o prefixo, handler, caminho do OpenAPI)."""
    return [("/activity/sessions", ActivitySessionsHandler, "/activity/sessions")]
