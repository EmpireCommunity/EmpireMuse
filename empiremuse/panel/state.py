"""Estado compartilhado do painel: um único ``SessionStore``, ``TaskRunner`` e serviço de formulários por pool (contrato T-456 §6).

Fica fora de ``build_panel_app`` porque a API externa, o painel genérico e o apagamento de dados (``revoke_user``) usam os
mesmos objetos, inclusive com o painel genérico desligado. Os serviços de formulário também são únicos: o lock por escopo
(servidor, bot ou usuário) vale entre o painel genérico e a API, que gravam os mesmos documentos.
Ficam **fora** daqui os serviços presos a uma chave de assinatura (Jukebox, reset de rádio, apagar): cada consumidor os
constrói com a chave dele (``cookie_secret`` no genérico, subchave derivada na API), por cima dos serviços únicos.

Persistência das sessões (T-PZ-SESS, D1): ligada quando ``PANEL_SESSION_PERSIST`` é verdadeiro, há banco no pool e um segredo
**persistente** (``EXTERNAL_PANEL_SIGNING_SECRET`` no modo externo, ``PANEL_COOKIE_SECRET`` definido no genérico; nunca o gerado na
subida). ``PANEL_SESSION_PERSIST=false`` apaga o que estava guardado.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any, Callable, Optional

from empiremuse.panel.services.account import AccountService
from empiremuse.panel.services.service import SettingsService
from empiremuse.panel.services.tasks import TaskRunner
from empiremuse.panel.sessions import SessionStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PanelState:
    session_store: SessionStore
    task_runner: TaskRunner
    settings_service: SettingsService
    account_service: AccountService


@dataclass(frozen=True)
class SessionSecret:
    """A fonte persistente da chave do MAC: o NOME vai ao log, o valor nunca."""

    name: str
    value: str


def ensure_panel_state(
    pool: Any,
    limits: Any,
    *,
    clock: Callable[[], float] = time.monotonic,
    session_clock: Callable[[], float] = time.time,
    session_secret: Optional[SessionSecret] = None,
) -> PanelState:
    """O estado do pool; cria (e registra em ``pool.panel_sessions`` e ``pool.panel_tasks``) o que ainda não existe.

    ``limits`` é qualquer objeto com ``session_ttl_hours`` e ``session_idle_minutes`` (``PanelSettings``). O store usa
    ``session_clock`` (epoch, o relógio único do C3); o resto segue no ``clock`` monótono.
    """
    store = getattr(pool, "panel_sessions", None)
    if not isinstance(store, SessionStore):
        store = pool.panel_sessions = SessionStore(limits, clock=session_clock)
        _configure_persistence(pool, store, limits, session_secret)
    runner = getattr(pool, "panel_tasks", None)
    if not isinstance(runner, TaskRunner):
        runner = pool.panel_tasks = TaskRunner(clock=clock)
    forms = getattr(pool, "panel_forms", None)
    if not isinstance(forms, SettingsService):
        forms = pool.panel_forms = SettingsService(getattr(pool, "user_locks", None))
    accounts = getattr(pool, "panel_accounts", None)
    if not isinstance(accounts, AccountService):
        accounts = pool.panel_accounts = AccountService(forms)
    return PanelState(store, runner, forms, accounts)


def _is_banned(pool: Any) -> Callable[[str], bool]:
    from empiremuse.utils.user_ban import user_bans_of  # tardio: o painel não carrega o bot ao importar

    def check(user_id: str) -> bool:
        bans = user_bans_of(pool)
        return bans is not None and bans.loaded and bans.is_blocked(user_id)

    return check


def _configure_persistence(pool: Any, store: SessionStore, limits: Any, secret: Optional[SessionSecret]) -> None:
    from empiremuse.panel.session_persistence import backend_for, build_persistence, purge_with_retry

    if not getattr(limits, "session_persist", True):
        backend = backend_for(pool)
        if backend is not None:
            _schedule(pool, purge_with_retry(backend))
        return
    if secret is None or not secret.value:
        logger.info("Sessões do painel: persistência desligada (sem segredo persistente).")
        return
    persistence = build_persistence(
        pool, source=secret.name, secret=secret.value, epoch=int(getattr(limits, "session_epoch", 1))
    )
    if persistence is None:
        return
    store.attach(persistence, is_blocked=_is_banned(pool))
    if not _schedule(pool, store.start()):
        store.detach()  # sem laço de eventos (não ocorre no bot): só memória, como antes
        logger.warning("Sessões do painel: sem laço de eventos; persistência desligada nesta subida.")


def _schedule(pool: Any, work: Coroutine[Any, Any, Any]) -> bool:
    """Agenda no laço do pool (o que roda o servidor web); fora dele, no laço corrente. ``False`` se não há laço."""
    loop = getattr(pool, "loop", None)
    if loop is None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            work.close()
            return False
    task = loop.create_task(work)
    tasks = getattr(pool, "panel_session_tasks", None)
    if not isinstance(tasks, set):
        tasks = set()
        pool.panel_session_tasks = tasks
    tasks.add(task)  # referência forte até terminar (o laço só guarda referência fraca)
    task.add_done_callback(tasks.discard)
    return True
