"""Painel web do EmpireMuse: sub-aplicação Tornado isolada sob ``/painel``.

Roda no mesmo processo, porta e loop do servidor web (``web_app``). ``make_router`` separa
``/painel`` do aplicativo principal (``/`` e ``/ws`` permanecem intactos).
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

import tornado.routing
import tornado.web

from empiremuse.panel.authz import GuildAuthorizer
from empiremuse.panel.handlers.account import AccountHandler, FavoritesExportHandler
from empiremuse.panel.handlers.auth import CallbackHandler, LoginHandler, LogoutHandler
from empiremuse.panel.handlers.base import NotFoundHandler, PanelStaticHandler
from empiremuse.panel.handlers.erase import ERASE_PATH, AccountEraseHandler
from empiremuse.panel.handlers.pages import HealthHandler, IndexHandler, RedirectToIndexHandler
from empiremuse.panel.handlers.servers import ServerDetailHandler, ServersHandler
from empiremuse.panel.handlers.jukebox import JukeboxHandler, JukeboxTaskHandler, LegacyChannelHandler
from empiremuse.panel.handlers.radio_favorites import RadioFavoritesHandler, RadioFavoritesLocalHandler
from empiremuse.panel.handlers.radio_logo import LOGO_ROUTE, RadioLogoHandler
from empiremuse.panel.handlers.radio import (
    RadioChatHandler,
    RadioConfigHandler,
    RadioNewHandler,
    RadioResetHandler,
    RadioLocalHandler,
    RadioReserveHandler,
    RadiosHandler,
    RadioStationHandler,
    RadioStationItemHandler,
    RadioStationSearchHandler,
    RadioStationsHandler,
)
from empiremuse.panel.handlers.settings import WRITE_LIMIT_PER_MINUTE, LinksExportHandler, SettingsHandler
from empiremuse.panel.oauth import DiscordOAuthClient, make_client_provider
from empiremuse.panel.ratelimit import RateLimiter
from empiremuse.panel.services.account import AccountService
from empiremuse.panel.services.account_erase import AccountEraseService
from empiremuse.panel.services.jukebox import JukeboxService
from empiremuse.panel.services.radio_setup import RadioSetupService
from empiremuse.panel.services.service import SettingsService
from empiremuse.panel.sessions import LoginAttemptStore
from empiremuse.panel.settings import PanelSettings
from empiremuse.panel.state import SessionSecret, ensure_panel_state

if TYPE_CHECKING:
    from empiremuse.utils.client import BotPool

PANEL_DIR = Path(__file__).resolve().parent
PANEL_PREFIX = "/painel"
STATIC_URL_PREFIX = PANEL_PREFIX + "/static/"
logger = logging.getLogger(__name__)
_PANEL_PATH_PATTERN = PANEL_PREFIX + r"(?:/.*)?"


def _log_request(handler: tornado.web.RequestHandler) -> None:
    """Log de acesso sem query string (``code`` e ``state`` do OAuth ficam fora dos logs)."""
    status = handler.get_status()
    level = logging.WARNING if status >= 400 else logging.DEBUG
    logger.log(level, "%d %s %s", status, handler.request.method, handler.request.path)


def build_panel_app(
    pool: BotPool,
    settings: PanelSettings,
    *,
    oauth_client: Optional[DiscordOAuthClient] = None,
    clock: Callable[[], float] = time.monotonic,
    session_clock: Callable[[], float] = time.time,
) -> Optional[tornado.web.Application]:
    """Cria a aplicação do painel, ou ``None`` quando ele está desligado.

    ``oauth_client`` é injetável (testes); sem ele, o client_id vem de ``PANEL_OAUTH_CLIENT_ID`` ou da
    aplicação do primeiro bot do pool, resolvido no primeiro login.
    """
    if not settings.enabled:
        return None

    # Um só store, runner e serviço de formulários por pool: a API externa e o apagamento de dados (``destroy_user``)
    # usam os mesmos (o lock por escopo vale entre os dois painéis).
    # T-PZ-SESS: o store no relógio de parede (C3) e persistido só com PANEL_COOKIE_SECRET definido (nunca o gerado, D1)
    secret = SessionSecret("PANEL_COOKIE_SECRET", settings.cookie_secret) if settings.cookie_secret_defined else None
    state = ensure_panel_state(pool, settings, clock=clock, session_clock=session_clock, session_secret=secret)
    session_store, task_runner, settings_service = state.session_store, state.task_runner, state.settings_service
    return tornado.web.Application(
        [
            (PANEL_PREFIX, RedirectToIndexHandler),
            (PANEL_PREFIX + "/", IndexHandler),
            (PANEL_PREFIX + "/saude", HealthHandler),
            (PANEL_PREFIX + "/login", LoginHandler),
            (PANEL_PREFIX + "/callback", CallbackHandler),
            (PANEL_PREFIX + "/logout", LogoutHandler),
            (PANEL_PREFIX + "/conta", AccountHandler),
            (PANEL_PREFIX + "/conta/favoritos/exportar", FavoritesExportHandler),
            (ERASE_PATH, AccountEraseHandler),
            (PANEL_PREFIX + "/servidores", ServersHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})", ServerDetailHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/links/exportar", LinksExportHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/jukebox/tarefas/(.*)", JukeboxTaskHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/jukebox", JukeboxHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/canal((?:/tarefas/[A-Za-z0-9_-]{32})?)", LegacyChannelHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/radios/nova", RadioNewHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/radios/([^/]+)/config", RadioConfigHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/radios/([^/]+)/reset", RadioResetHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/radios/favoritas", RadioFavoritesHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/radios/favoritas/local", RadioFavoritesLocalHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/radios/estacoes", RadioStationsHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/radios/estacoes/([0-9a-f]{24})", RadioStationItemHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/radios/([^/]+)/estacoes", RadioStationSearchHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/radios/([^/]+)/estacao", RadioStationHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/radios/([^/]+)/local", RadioLocalHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/radios/([^/]+)/reserva", RadioReserveHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/radios/([^/]+)", RadioChatHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/radios", RadiosHandler),
            (PANEL_PREFIX + r"/servidores/([0-9]{1,20})/([^/]+)", SettingsHandler),
            (LOGO_ROUTE, RadioLogoHandler),
            (PANEL_PREFIX + "/.*", NotFoundHandler),
        ],
        debug=False,
        template_path=str(PANEL_DIR / "templates"),
        static_path=str(PANEL_DIR / "static"),
        static_url_prefix=STATIC_URL_PREFIX,
        static_handler_class=PanelStaticHandler,
        default_handler_class=NotFoundHandler,
        xsrf_cookies=True,
        xsrf_cookie_kwargs={"httponly": True, "samesite": "Lax", "secure": not settings.insecure_cookies},
        cookie_secret=settings.cookie_secret,
        log_function=_log_request,
        panel_settings=settings,
        pool=pool,
        session_store=session_store,
        attempt_store=LoginAttemptStore(clock=clock),
        rate_limiter=RateLimiter(clock=clock),
        oauth_provider=make_client_provider(pool, settings, oauth_client),
        authorizer=GuildAuthorizer(pool, clock=clock),
        settings_service=settings_service,
        account_service=state.account_service,
        account_erase_service=AccountEraseService(clock=session_store.now),  # C3: o relógio do store, nunca outro
        task_runner=task_runner,
        jukebox_service=JukeboxService(task_runner, settings_service, settings.cookie_secret, clock),
        radio_setup_service=RadioSetupService(settings.cookie_secret, clock),
        write_limiter=RateLimiter(limit=WRITE_LIMIT_PER_MINUTE, clock=clock),
    )


def make_router(
    main_app: tornado.web.Application, panel_app: Optional[tornado.web.Application]
) -> tornado.routing.Router:
    """Envia ``/painel`` e ``/painel/...`` ao painel e todo o resto ao aplicativo principal."""
    rules = []
    if panel_app is not None:
        rules.append(tornado.routing.Rule(tornado.routing.PathMatches(_PANEL_PATH_PATTERN), panel_app))
    rules.append(tornado.routing.Rule(tornado.routing.AnyMatches(), main_app))
    return tornado.routing.RuleRouter(rules)
