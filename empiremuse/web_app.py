# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Optional

import aiohttp
import disnake
import tornado.httpserver
import tornado.httputil
import tornado.ioloop
import tornado.routing
import tornado.template
import tornado.web
import tornado.websocket
from packaging import version

from empiremuse import paths
from empiremuse.config_loader import load_config, resolve_port
from empiremuse.rules.app_profile import panel_url_of
from empiremuse.rules.client_ip import (
    UNKNOWN_PEER,
    IPNetwork,
    parse_trusted_proxy_cidrs,
    proxy_header_ignored_from_private_peer,
    resolve_client_ip,
)
from empiremuse.rules.rpc_proof import DeniedBudget, LogThrottle, proof_ip_key
from empiremuse.rules.servers import is_main_identifier
from empiremuse.rules.user_ban import RPC_BLOCKED_REASON
from empiremuse.rpc_protocol import (
    BOT_OPS,
    BOT_TO_USER_FIELDS,
    CLOSE_MALFORMED,
    CLOSE_RATE_LIMITED,
    CLOSE_REFUSED,
    CLOSE_TRY_AGAIN_LATER,
    CLOSE_UNAUTHORIZED,
    MAX_BOT_IDS,
    MAX_CONNECTIONS,
    MAX_MESSAGE_SIZE,
    WEBSOCKET_PING_INTERVAL,
    WEBSOCKET_PING_TIMEOUT,
    MAX_USER_IDS,
    PROOF_DENIED_CACHE_SIZE,
    PROOF_DENIED_LIMIT,
    PROOF_DENIED_REASON,
    PROOF_DENIED_WINDOW,
    PROOF_LOG_INTERVAL,
    PROOF_RATE_REASON,
    BUSY_REASON,
    RPC_KEY_HEADER,
    TOKEN_LENGTHS,
    USER_OP,
    USER_TO_BOT_FIELDS,
    RateLimiter,
    authenticates,
    get_rpc_secret,
    is_valid_id,
    is_valid_id_list,
    normalize_origin,
    parse_allowed_origins,
    parse_app_version,
    pick_fields,
    same_secret,
)
from empiremuse.rules.bot_name import bot_display_name
from empiremuse.utils import branding
from empiremuse.utils.rpc_proof import ProofUnavailable, TokenProof

# Limite de corpo de requisição da porta inteira (painel, relé do RPC e página de status): 64 KiB.
MAX_BODY_SIZE = 64 * 1024
RPC_ERASED_REASON = (
    "Dados apagados."  # motivo padrão de ``close_rpc_for`` (apagamento); o banimento passa ``RPC_BLOCKED_REASON``
)

if TYPE_CHECKING:
    from empiremuse.utils.client import BotPool

logging.getLogger("tornado.access").disabled = True

logger = logging.getLogger(__name__)

PUBLIC_BIND_ADDRESSES = ("0.0.0.0", "::")
DEFAULT_BIND_ADDRESS = "0.0.0.0"

users_ws = {}
bots_ws = []

# Um aviso de "prova indisponível" por intervalo (o banco instável gera uma rajada de recusas 1013).
_proof_unavailable_log = LogThrottle(PROOF_LOG_INTERVAL, time.monotonic)


minimal_version = version.parse("2.6.1")

_status_loader_cache = None


def _status_loader() -> tornado.template.Loader:
    """Loader dos templates da página de status (autoescape ligado por padrão no Tornado)."""
    global _status_loader_cache
    if _status_loader_cache is None:
        _status_loader_cache = tornado.template.Loader(str(paths.PACKAGE_DIR / "templates"))
    return _status_loader_cache


class IndexHandler(tornado.web.RequestHandler):
    def set_default_headers(self):
        # Sem CSP: a página usa <style>/<script> embutidos. Estes três bastam contra sniffing, iframe e vazamento de URL.
        self.set_header("X-Content-Type-Options", "nosniff")
        self.set_header("X-Frame-Options", "DENY")
        self.set_header("Referrer-Policy", "same-origin")

    def initialize(self, pool: Optional[BotPool] = None, config: dict = None):
        self.pool = pool
        self.config = config

    async def prepare(self):
        bots = [asyncio.create_task(bot.wait_until_ready()) for bot in self.pool.bots if not bot.is_ready()]

        if bots:
            self.write("")
            await self.flush()
            await asyncio.wait(bots, timeout=7)

    async def get(self):
        try:
            killing_state = self.pool.killing_state
        except Exception:
            killing_state = False

        ready_bots = []
        pending_bots = []

        if killing_state is not True:
            # ordem dos tokens (a de carga do pool); o principal vem do contrato do pool, nunca da posição
            for bot in self.pool.bots:
                if bot.is_ready():
                    ready_bots.append(
                        {
                            "principal": is_main_identifier(bot.identifier),
                            "nome": str(bot.user),
                            "avatar": bot.user.display_avatar.replace(size=256, static_format="png").url,
                            "servidores": len(bot.guilds),
                            "convite": disnake.utils.oauth_url(
                                bot.user.id,
                                permissions=disnake.Permissions(bot.config["INVITE_PERMISSIONS"]),
                                scopes=("bot", "applications.commands"),
                            ),
                        }
                    )
                else:
                    pending_bots.append(bot.identifier)

        commit = self.pool.commit or ""

        self.write(
            _status_loader()
            .load("status.html")
            .generate(
                reiniciando=killing_state is True,
                prontos=ready_bots,
                pendentes=pending_bots,
                falhas=[(str(k), str(v)) for k, v in self.pool.failed_bots.items()],
                rpc_auth=bool(self.config["ENABLE_RPC_AUTH"]),
                rpc_app_url=branding.RPC_APP_RELEASES_URL,
                prefixo=self.pool.config["DEFAULT_PREFIX"],
                commit=commit,
                commit_url=f"{self.pool.remote_git_url}/commit/{commit}" if commit else "",
                painel_url=self.pool.public_panel_url,
                nome_bot=bot_display_name(self.pool),
                repo_url=branding.REPO_URL,
                license_url=branding.LICENSE_URL,
            )
        )


class WebSocketHandler(tornado.websocket.WebSocketHandler):
    """Relé entre o app de Rich Presence (usuários) e os bots.

    Só uma conexão autenticada (``X-RPC-Key``) e registrada com ``"bot": true`` é tratada como bot e pode enviar
    dados aos usuários. A autenticação por token (``ENABLE_RPC_AUTH``) é decidida pela configuração do servidor.
    """

    def initialize(
        self,
        config: Optional[dict] = None,
        connections: Optional[set] = None,
        is_blocked: Optional[Callable[[int], bool]] = None,
        token_verifier: Optional[TokenProof] = None,
        trusted_ip: bool = False,
        denied_budget: Optional[DeniedBudget] = None,
    ):
        config = config or {}
        self.is_blocked = is_blocked or (
            lambda _user_id: False
        )  # E5: ``UserBans.is_blocked`` do pool; sem ele ninguém é bloqueado
        self.rpc_secret = get_rpc_secret(config)
        self.server_auth = bool(config.get("ENABLE_RPC_AUTH"))
        self.allowed_origins = parse_allowed_origins(config.get("RPC_ALLOWED_ORIGINS"))
        self.connections = connections if connections is not None else set()
        # Sem padrão permissivo: ``None`` quer dizer "sem prova", e só ``run_app`` decide isso (um por ``run_app``, como ``connections``).
        self.token_verifier = token_verifier
        self.trusted_ip = trusted_ip
        self.denied_budget = denied_budget

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.user_ids: list = []
        self.bot_ids: list = []
        self.token = ""
        self.blocked = False
        self.authenticated = False
        self.is_bot = False
        self.rejected = False
        self.rate_limiter = RateLimiter()

    def check_origin(self, origin: str) -> bool:
        # Clientes nativos (app e bot) não enviam Origin e nem chegam aqui; navegadores só passam na mesma origem
        # ou se a origem estiver em RPC_ALLOWED_ORIGINS.
        return super().check_origin(origin) or normalize_origin(origin) in self.allowed_origins

    def open(self, *args, **kwargs):
        if len(self.connections) >= MAX_CONNECTIONS:
            self._reject(CLOSE_TRY_AGAIN_LATER, BUSY_REASON)
            return

        self.connections.add(self)
        self.authenticated = same_secret(self.request.headers.get(RPC_KEY_HEADER), self.rpc_secret)

    def _reject(self, code: int, reason: str) -> None:
        self.rejected = True
        self.close(code=code, reason=reason)

    def _disconnect(self, reason: str) -> None:
        self.write_message(json.dumps({"op": "disconnect", "reason": reason}))
        self._reject(CLOSE_REFUSED, "Desconectado.")

    def _parse(self, message) -> Optional[dict]:
        try:
            data = json.loads(message)
        except (ValueError, RecursionError) as e:
            logger.warning("Relé RPC: mensagem descartada, JSON inválido (%s).", type(e).__name__)
        else:
            if isinstance(data, dict):
                return data
            logger.warning("Relé RPC: mensagem descartada, o JSON não é um objeto (ValueError).")

        self._reject(CLOSE_MALFORMED, "Mensagem inválida.")
        return None

    def on_message(self, message) -> Optional[Awaitable[None]]:
        # Devolve o awaitable do registro: o Tornado só lê a próxima mensagem da conexão depois dele (a ordem por conexão).
        if self.rejected:
            return

        if not self.is_bot and not self.rate_limiter.allow():
            self._reject(CLOSE_RATE_LIMITED, "Mensagens demais em pouco tempo.")
            return

        data = self._parse(message)
        if data is None:
            return

        if self.is_bot:
            self._on_bot_message(data)
        elif "user_ids" in data:
            return self._on_registration(data)
        else:
            self._on_message_without_ids(data)
        return None

    def _on_message_without_ids(self, data: dict) -> None:
        if data.get("bot_id") or "user" in data:
            # Dado bot -> usuário de uma conexão que não é um bot autenticado e registrado.
            self._reject(CLOSE_UNAUTHORIZED, "Não autorizado.")
            return

        logger.info("Relé RPC: desconectando %s por falta de ids de usuário.", self.request.remote_ip)
        self._disconnect("Desconectando por falta de ids de usuário")

    def _on_registration(self, data: dict) -> Optional[Awaitable[None]]:
        if data.get("bot"):
            self._register_bot(data)
            return None
        return self._register_user(data)

    def _register_bot(self, data: dict) -> None:
        if not self.authenticated:
            self._reject(CLOSE_UNAUTHORIZED, "Não autorizado.")
            return

        ids = data["user_ids"]
        if not is_valid_id_list(ids, MAX_BOT_IDS):
            self._reject(CLOSE_MALFORMED, "Lista de ids inválida.")
            return

        logger.debug("Nova conexão - Bot: %s %s", ids, self.request.remote_ip)
        self.bot_ids = ids
        self.is_bot = True
        bots_ws.append(self)

    async def _register_user(self, data: dict) -> None:
        ids = data["user_ids"]
        if not is_valid_id_list(ids):
            self._reject(CLOSE_MALFORMED, "Lista de ids inválida.")
            return

        if parse_app_version(data.get("version")) < minimal_version:
            self._disconnect(
                "Versão do app não suportado! Certifique-se de que está usando "
                f"a versão mais recente do app ({minimal_version} ou superior)."
            )
            return

        if len(ids) > MAX_USER_IDS:
            self._disconnect(f"Você está tentando conectar mais de {MAX_USER_IDS} usuários consecutivamente...")
            return

        token = data.get("token") or ""
        if not isinstance(token, str) or len(token) not in TOKEN_LENGTHS:
            self._disconnect("O token precisa ter 50 caracteres...")
            return

        ids = list(dict.fromkeys(ids))  # um ID repetido gera uma consulta só
        if self.token_verifier is not None:
            ids = await self._prove_ownership(ids, token)
            if ids is None:
                return

        # E5 (Q14): o ID banido tem os MESMOS efeitos locais de um livre (entra em ``user_ids`` e ``users_ws``; ``_forget_users`` e
        # ``_replace_session`` se comportam igual; o token é guardado igual), senão o estado de banimento vazaria por quem é derrubado. A
        # diferença é só para fora: ``_relay_registration`` o tira do repasse aos bots e ``_on_bot_message`` não entrega nada a ele. O aviso de
        # bloqueio só existe em ``close_rpc_for``, para a conexão que já estava aberta quando o ban foi aplicado.
        self._forget_users()
        self.user_ids = ids
        self.token = token
        for u in ids:
            logger.debug("Nova conexão - User: %s", u)

        for u_id in ids:
            self._replace_session(u_id)

        self._relay_registration(data)

    async def _prove_ownership(self, ids: list[int], token: str) -> Optional[list[int]]:
        """Os IDs que o token enviado prova (``None`` se o registro já foi respondido ou a conexão fechou).

        Nada daqui escreve ID ou token no log, nem consulta banimento. Efeito local e repasse só depois, no bloco síncrono de quem chama.
        """
        key = proof_ip_key(self.request.remote_ip, self.trusted_ip)
        if key is not None and self.denied_budget is not None and self.denied_budget.exhausted(key):
            self._reject(CLOSE_RATE_LIMITED, PROOF_RATE_REASON)  # antes de qualquer consulta
            return None

        unavailable: Optional[ProofUnavailable] = None
        verified: frozenset[int] = frozenset()
        try:
            verified = await self.token_verifier.verify(ids, token)
        except ProofUnavailable as exc:
            unavailable = exc

        if self.ws_connection is None or self.ws_connection.is_closing():
            return None  # fechou (``close`` do handler ou do protocolo, como o ping) durante a prova: nada de ``users_ws``, de sessão deslocada nem de repasse

        if unavailable is not None:
            self._warn_proof_unavailable(unavailable)
            self._reject(CLOSE_TRY_AGAIN_LATER, BUSY_REASON)  # sem ``op disconnect``: o app reconecta
            return None

        if not verified:
            if key is not None and self.denied_budget is not None:
                self.denied_budget.record(key)
            self._disconnect(PROOF_DENIED_REASON)
            return None

        return [i for i in ids if i in verified]

    @staticmethod
    def _warn_proof_unavailable(exc: ProofUnavailable) -> None:
        suppressed = _proof_unavailable_log.take()
        if suppressed is None:
            return
        cause = exc.args[0] if exc.args else type(exc).__name__
        logger.warning(
            "Relé RPC: prova do token indisponível (%s); registros recusados com 1013 (%d suprimidos desde o último aviso).",
            cause,
            suppressed,
        )

    def _replace_session(self, user_id: int) -> None:
        previous = users_ws.get(user_id)
        users_ws[user_id] = self
        if previous is None or previous is self:
            return

        try:
            previous.write_message(json.dumps({"op": "disconnect", "reason": "Nova sessão iniciada em outro local..."}))
            previous.close(code=CLOSE_REFUSED)
        except tornado.websocket.WebSocketClosedError:
            pass

    def _relay_registration(self, data: dict) -> None:
        allowed = [u for u in self.user_ids if not self.is_blocked(u)]  # o banido nunca chega aos bots
        if not allowed:
            return  # o lado do bot ignora ``user_ids`` vazio (``if not users: continue``): enviar não mudaria nada
        payload = {"op": USER_OP, "user_ids": allowed}
        if isinstance(data.get("version"), str):
            payload["version"] = data["version"]

        encoded = json.dumps(pick_fields(payload, USER_TO_BOT_FIELDS))
        for w in list(bots_ws):
            try:
                w.write_message(encoded)
            except Exception as e:
                logger.warning("Relé RPC: falha ao repassar o registro ao bot %s (%s).", w.bot_ids, type(e).__name__)

    def _on_bot_message(self, data: dict) -> None:
        if "user_ids" in data:
            self._reject(CLOSE_MALFORMED, "Registro duplicado.")
            return

        user_id = data.get("user")
        if data.get("op") not in BOT_OPS or not is_valid_id(user_id):
            logger.warning("Relé RPC: mensagem do bot %s ignorada, formato inesperado.", self.bot_ids)
            return

        if self.is_blocked(
            user_id
        ):  # banido: nada é entregue; vem ANTES da auth, de ``target.blocked`` e de ``_token_error`` (cobre o ban parcial)
            return

        target = users_ws.get(user_id)
        if target is None:
            return

        payload = pick_fields(data, BOT_TO_USER_FIELDS)

        if self.server_auth:
            if authenticates(data.get("token"), target.token):
                target.blocked = False
            elif target.blocked:
                return
            else:
                target.blocked = True
                payload = self._token_error(payload)

        try:
            target.write_message(json.dumps(payload))
        except Exception as e:
            logger.warning("Relé RPC: falha ao entregar dados ao usuário %s (%s).", user_id, type(e).__name__)

    @staticmethod
    def _token_error(payload: dict) -> dict:
        error = {k: v for k, v in payload.items() if k not in ("track",)}
        error.update(
            {
                "op": "exception",
                "message": "token inválido! Por via das dúvidas gere um novo token usando o comando no "
                "bot: /rich_presence.",
            }
        )
        return error

    def _forget_users(self) -> None:
        """Remove só as sessões que ainda pertencem a esta conexão (outra pode ter assumido o mesmo id)."""
        for u_id in self.user_ids:
            if users_ws.get(u_id) is self:
                del users_ws[u_id]
        self.user_ids = []

    def on_close(self):
        self.connections.discard(self)

        if self.user_ids:
            for u in self.user_ids:
                logger.debug("Conexão Finalizada - User: %s", u)
            self._forget_users()
        elif self.is_bot:
            self._on_bot_close()
        else:
            logger.debug("Conexão Finalizada - IP: %s", self.request.remote_ip)

    def _on_bot_close(self) -> None:
        logger.debug("Conexão Finalizada - Bot ID's: %s", self.bot_ids)

        if self in bots_ws:
            bots_ws.remove(self)

        data = {"op": "close", "bot_id": self.bot_ids}

        for w in list(users_ws.values()):
            if w.blocked:
                continue

            try:
                w.write_message(data)
            except Exception as e:
                logger.warning(
                    "Relé RPC: falha ao avisar os usuários %s sobre o fim da conexão do bot (%s).",
                    w.user_ids,
                    type(e).__name__,
                )


def _is_rpc_blocked(pool: BotPool, user_id: int) -> bool:
    bans = getattr(pool, "user_bans", None)  # sem importar ``utils.user_ban``: a lista de banidos vem do pool
    return bans is not None and bans.is_blocked(user_id)


def close_rpc_for(user_id: int, reason: str = RPC_ERASED_REASON) -> bool:
    """Fecha a conexão RPC aberta do usuário (apagar o token no banco não derruba uma conexão já autenticada).

    A conexão inteira cai, inclusive para outros ids que ela tenha registrado: o app reconecta, e cada id volta a se
    autenticar pelo token que tem no banco. Devolve se havia conexão. Outras conexões não são tocadas.
    """
    connection = users_ws.get(user_id)
    if connection is None:
        return False
    try:
        connection.write_message(json.dumps({"op": "disconnect", "reason": reason}))
    except tornado.websocket.WebSocketClosedError:
        pass
    connection._forget_users()
    connection._reject(CLOSE_REFUSED, "Desconectado.")
    return True


class WSClient:
    def __init__(self, url: str, pool: BotPool):
        self.url: str = url
        self.pool = pool
        self.all_bots = None
        self.connection = None
        self.backoff: int = 7
        self.data: dict = {}
        self.session: Optional[aiohttp.ClientSession] = None
        self.connect_task = []
        self.registered = False

    @property
    def rpc_headers(self) -> dict:
        return {RPC_KEY_HEADER: get_rpc_secret(self.pool.config)}

    async def connect(self):
        for t in self.connect_task:
            try:
                t.cancel()
            except Exception:
                continue

        if not self.session:
            self.session = aiohttp.ClientSession()

        self.registered = False

        self.connection = await self.session.ws_connect(self.url, headers=self.rpc_headers, heartbeat=30)

        self.backoff = 7

        logger.debug("RPC client conectado, sincronizando rpc dos bots...")

        if not self.all_bots:
            self.all_bots = self.pool.get_all_bots()

        self.connect_task = [asyncio.create_task(self.connect_bot_rpc())]

    @property
    def is_connected(self):
        return self.connection and not self.connection.closed

    async def connect_bot_rpc(self):
        bot_ids = set()

        for bot in self.all_bots:
            await bot.wait_until_ready()
            bot_ids.add(bot.user.id)

        if not bot_ids:
            logger.debug("Conexão com servidor RPC ignorada: lista de bots vazia...")
            return

        await self._send_json(
            {"user_ids": list(bot_ids), "bot": True, "auth_enabled": self.pool.config["ENABLE_RPC_AUTH"]}
        )
        self.registered = True

        await asyncio.sleep(1)

        for bot in self.all_bots:
            for player in bot.music.players.values():
                if not player.guild.me.voice:
                    continue

                if player.guild.me.voice.channel.voice_states:
                    bot.loop.create_task(player.process_rpc(player.last_channel))

        logger.debug("[RPC client] Os dados de rpc foram sincronizados com sucesso.")

    async def send(self, data: dict):
        # O servidor só aceita dados do bot depois do registro; o que for gerado antes é reenviado pela
        # sincronização de ``connect_bot_rpc``, que roda logo após o registro.
        if not self.registered:
            return

        await self._send_json(data)

    async def _send_json(self, data: dict):
        if not self.is_connected:
            return

        try:
            await self.connection.send_json(data)
        except Exception as e:
            logger.warning("Cliente RPC: falha ao enviar dados ao servidor (%s).", type(e).__name__)

    def clear_tasks(self):
        for t in self.connect_task:
            try:
                t.cancel()
            except Exception:
                continue

        self.connect_task.clear()

    async def ws_loop(self):
        while True:
            try:
                if not self.is_connected:
                    self.clear_tasks()
                    await self.connect()

            except Exception as e:
                if isinstance(e, aiohttp.WSServerHandshakeError):
                    logger.warning(
                        "Falha ao conectar no servidor RPC, tentando novamente em %s segundo(s).", int(self.backoff)
                    )
                else:
                    logger.warning(
                        "Conexão com servidor RPC perdida - Reconectando em %s segundo(s).", int(self.backoff)
                    )

                await asyncio.sleep(self.backoff)
                self.backoff *= 2.5
                continue

            try:
                message = await self.connection.receive()
            except (aiohttp.ClientError, ConnectionError) as e:
                # O aiohttp responde o PING com PONG dentro do ``receive``; num transporte que está fechando isso levanta.
                # Fecha e deixa o caminho de reconexão do topo do laço seguir (sem isso a tarefa do cliente RPC morre calada).
                logger.warning(
                    "Conexão com servidor RPC perdida (%s) - Reconectando em %s segundo(s).",
                    type(e).__name__,
                    int(self.backoff),
                )
                await self.connection.close()
                await asyncio.sleep(self.backoff)
                continue

            if message.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                logger.warning("RPC Websocket Closed: %s - reconectando em %ss", message.extra, self.backoff)
                await asyncio.sleep(self.backoff)
                continue

            elif message.type in (aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSE):
                if self.connection.close_code == CLOSE_UNAUTHORIZED:
                    logger.warning(
                        "Cliente RPC: o servidor recusou o registro (confira se RPC_SERVER_SECRET é o mesmo nos dois lados)."
                    )
                logger.debug("RPC Websocket Finalizado: %s", message.extra)
                return

            try:
                data = json.loads(message.data)
            except (ValueError, RecursionError) as e:
                logger.warning("Cliente RPC: mensagem descartada, JSON inválido (%s).", type(e).__name__)
                continue

            users = data.get("user_ids") if isinstance(data, dict) else None

            if not users or not isinstance(users, list):
                continue

            op = data.get("op")

            if op == USER_OP:
                for bot in self.all_bots:
                    for player in bot.music.players.values():
                        if not player.guild.me.voice:
                            continue
                        vc = player.guild.me.voice.channel
                        vc_user_ids = [i for i in vc.voice_states if i in users]
                        if vc_user_ids:
                            bot.loop.create_task(player.process_rpc(vc))
                            for i in vc_user_ids:
                                users.remove(i)


def make_router(main_app: tornado.web.Application, panel_app: Optional[tornado.web.Application]):
    """``empiremuse.panel.make_router``, com o painel importado só aqui: importar o bot não carrega o painel."""
    from empiremuse.panel import make_router as panel_make_router

    return panel_make_router(main_app, panel_app)


def _tcp_peer_ip(request: tornado.httputil.HTTPServerRequest) -> str | None:
    """O IP que abriu a conexão TCP, lido do socket (API pública), antes de o ``xheaders`` reescrever ``remote_ip``.

    ``None`` se não der para ler (conexão sem socket, já fechada ou soquete Unix).
    """
    try:
        name = request.connection.stream.socket.getpeername()  # type: ignore[union-attr]
        return str(name[0]) if isinstance(name, tuple) else None
    except AttributeError, OSError, IndexError:
        return None


class ClientIpRouter(tornado.routing.Router):
    """Ponto único do IP do visitante para o painel, a página de status e o relé ``/ws`` (tudo lê ``request.remote_ip``).

    Com proxy confiável, ``CF-Connecting-IP`` (válido) vira o IP da requisição, mas só se o par TCP estiver em
    ``PANEL_TRUSTED_PROXY_CIDRS``; um par fora da lista fica com o próprio IP, mesmo que mande o cabeçalho (ou o ``X-Forwarded-For``).
    Sem proxy confiável o cabeçalho é ignorado, porque um cliente direto poderia forjá-lo.
    """

    def __init__(
        self, inner: tornado.routing.Router, trust_proxy: bool, trusted_networks: tuple[IPNetwork, ...]
    ) -> None:
        self.inner = inner
        self.trust_proxy = trust_proxy
        self.trusted_networks = trusted_networks  # tupla vazia = ninguém é confiável (o mesmo sentido de PanelSettings)
        self._warned_unknown_peer = False
        self._warned_untrusted_private_peer = False

    def find_handler(self, request: tornado.httputil.HTTPServerRequest, **kwargs):
        if self.trust_proxy:
            if not self._warned_untrusted_private_peer and proxy_header_ignored_from_private_peer(
                request.headers, _tcp_peer_ip(request), self.trusted_networks
            ):
                self._warned_untrusted_private_peer = True
                logger.warning(
                    "Uma conexão de rede privada fora de PANEL_TRUSTED_PROXY_CIDRS mandou CF-Connecting-IP, X-Forwarded-For ou X-Real-IP; "
                    "o cabeçalho foi ignorado e o IP do visitante é o do par. Se esse é o seu proxy, liste a rede dele em "
                    "PANEL_TRUSTED_PROXY_CIDRS."
                )
            request.remote_ip = resolve_client_ip(
                request.headers, _tcp_peer_ip(request), request.remote_ip, self.trusted_networks
            )
            if request.remote_ip == UNKNOWN_PEER and not self._warned_unknown_peer:
                self._warned_unknown_peer = True
                logger.warning("Não foi possível ler o IP do par TCP; o IP do visitante fica como %s.", UNKNOWN_PEER)
        return self.inner.find_handler(request, **kwargs)


def _build_panel(pool: BotPool, config: dict, trusted_networks: tuple[IPNetwork, ...]):
    """Cria a aplicação do painel (None se desligado ou com configuração inválida; o servidor segue sem ele)."""
    from empiremuse.panel import build_panel_app
    from empiremuse.panel.settings import PanelConfigError, load_panel_settings

    try:
        settings = load_panel_settings(config, trusted_proxy_networks=trusted_networks)
    except PanelConfigError as e:
        logging.getLogger("empiremuse.panel").warning("Painel web desativado por configuração inválida: %s", e)
        return None

    panel_app = build_panel_app(pool, settings)
    if panel_app:
        logging.getLogger("empiremuse.panel").info("Painel web ativo em %s/painel/", settings.base_url)
    return panel_app


def _warn_if_exposed_without_auth(config: dict, bind_address: str) -> None:
    if bind_address in PUBLIC_BIND_ADDRESSES and not config.get("ENABLE_RPC_AUTH"):
        logger.warning(
            "Servidor RPC escutando em %s com ENABLE_RPC_AUTH desativado: qualquer cliente que alcance a porta pode "
            "registrar usuários. Ative ENABLE_RPC_AUTH ou restrinja WEB_BIND_ADDRESS (ex.: 127.0.0.1).",
            bind_address,
        )


def _build_registration_proof(pool: BotPool, config: dict) -> dict:
    """Os kwargs da rota ``/ws`` para a prova do token no registro (um verificador e um orçamento por ``run_app``).

    Só a auth desligada deixa o registro sem prova. Com ela ligada o verificador vai sempre para a rota, inclusive no relé sem banco: ele
    falha fechado (``ProofUnavailable`` a cada registro de usuário, close 1013) e o boot avisa com ERROR. Recusar o registro, e não a
    subida, mantém de pé o status e o repasse entre bots e se desfaz sozinho se o banco aparecer depois (o verificador lê o banco a cada prova).
    """
    if not config.get("ENABLE_RPC_AUTH"):
        return {}
    if pool.database is None:
        logger.error(
            "O relé RPC não tem acesso ao banco e ENABLE_RPC_AUTH está ligado: nenhum registro de usuário será aceito "
            "(a posse do ID não pode ser provada). Rode o relé no processo do bot (RUN_RPC_SERVER=true)."
        )
    return {
        "token_verifier": TokenProof(lambda: pool.database),
        "denied_budget": DeniedBudget(PROOF_DENIED_LIMIT, PROOF_DENIED_WINDOW, PROOF_DENIED_CACHE_SIZE, time.monotonic),
    }


def run_app(pool: BotPool, config: dict = None):
    if not config:
        try:
            config = pool.config
        except IndexError:
            pass

    from empiremuse.api.runtime import start_external_api  # só aqui: importar o bot não carrega a API

    pool.public_panel_url = ""
    external = start_external_api(pool, config)
    # A confiança do /ws e do status depende só da configuração, mesmo sem app genérico.
    trusted = bool(config.get("PANEL_TRUST_PROXY", False))
    trusted_networks, cidr_warnings = parse_trusted_proxy_cidrs(config.get("PANEL_TRUSTED_PROXY_CIDRS"))
    for warning in cidr_warnings:
        logger.warning("%s", warning)
    panel_app = None
    panel_routes = None
    if external.server is not None:
        from empiremuse.panel.redirect import build_redirect_app

        panel_routes = build_redirect_app(external.panel_url)
    elif not external.blocked:
        panel_app = _build_panel(pool, config, trusted_networks)  # sem modo externo, preserva a hospedagem própria
        panel_routes = panel_app
    ws_proof = _build_registration_proof(pool, config)

    app = tornado.web.Application(
        [
            (
                r"/",
                IndexHandler,
                {
                    "pool": pool,
                    "config": config,
                },
            ),
            (
                r"/ws",
                WebSocketHandler,
                {
                    "config": config,
                    "connections": set(),
                    "is_blocked": lambda user_id: _is_rpc_blocked(pool, user_id),
                    "trusted_ip": trusted,
                    **ws_proof,
                },
            ),
        ],
        websocket_max_message_size=MAX_MESSAGE_SIZE,
        websocket_ping_interval=WEBSOCKET_PING_INTERVAL,
        websocket_ping_timeout=WEBSOCKET_PING_TIMEOUT,
    )

    server = tornado.httpserver.HTTPServer(
        ClientIpRouter(make_router(app, panel_routes), trusted, trusted_networks),
        xheaders=trusted,
        max_body_size=MAX_BODY_SIZE,
    )
    bind_address = config.get("WEB_BIND_ADDRESS") or DEFAULT_BIND_ADDRESS
    _warn_if_exposed_without_auth(config, bind_address)
    server.listen(resolve_port(config.get("PORT")), address=bind_address)
    pool.public_panel_url = external.panel_url or panel_url_of(config.get("PANEL_BASE_URL"), panel_app is not None)
    return panel_app


def _shutdown_panel(panel_app) -> None:
    """Cancela as tarefas do painel em andamento (setup/reset da Jukebox) ao encerrar o servidor."""
    if panel_app is None:
        return
    try:
        tornado.ioloop.IOLoop.current().run_sync(panel_app.settings["task_runner"].shutdown, timeout=5)
    except Exception as exc:
        logging.getLogger(__name__).warning("Falha ao encerrar as tarefas do painel (%s)", type(exc).__name__)


def _shutdown_external_api(pool: BotPool, panel_app) -> None:
    """Fecha o listener da API externa e cancela as tarefas compartilhadas quando não há painel genérico para fazê-lo."""
    server = getattr(pool, "panel_api_server", None)
    if server is not None:
        server.stop()
    runner = getattr(pool, "panel_tasks", None)
    # API e genérico compartilham um único TaskRunner; com genérico, _shutdown_panel já o encerrou.
    if panel_app is None and runner is not None:
        try:
            tornado.ioloop.IOLoop.current().run_sync(runner.shutdown, timeout=5)
        except Exception as exc:
            logging.getLogger(__name__).warning("Falha ao encerrar as tarefas do painel (%s)", type(exc).__name__)


def start(pool: BotPool, config: dict = None):
    if not config:
        config = load_config()
    panel_app = run_app(pool, config=config)
    try:
        tornado.ioloop.IOLoop.instance().start()
    finally:
        _shutdown_panel(panel_app)
        _shutdown_external_api(pool, panel_app)


if __name__ == "__main__":
    start(BotPool())
