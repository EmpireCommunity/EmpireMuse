"""Painel legado (cookie) durante a restauração das sessões (T-PZ-SESS, contrato v2 §3 e §5 testes 7 e 8).

Antes do ``ready``: página pública, rota que exige sessão e login dão 503 (nunca "deslogado"); o logout vale assim mesmo e o id
revogado não volta depois da carga (C5).
"""

import pytest
import tornado.web

from empiremuse.panel import make_router
from empiremuse.panel.session_persistence import SessionPersistence, session_key
from empiremuse.panel.settings import load_panel_settings
from tests.panel.helpers_login import build_app, make_fake_oauth
from tests.panel.test_login_flow import LoginBase
from tests.panel.test_session_http import xsrf_headers
from tests.support.panel_sessions import FakeSessionBackend

pytestmark = pytest.mark.critical


class PanelNotReadyTest(LoginBase):
    def get_app(self):
        config = self.config_factory()
        self.fake = make_fake_oauth(load_panel_settings(config), **self.fake_kwargs)
        self.settings, app = build_app(config, self.clock, self.fake)
        self.panel_store = app.settings["session_store"]
        return make_router(tornado.web.Application([]), app)

    def hold_restore(self):
        persistence = SessionPersistence(
            FakeSessionBackend(), session_key("s" * 64, 1), source="TESTE", load_timeout_s=1
        )
        self.panel_store.attach(persistence)

    def test_8_antes_do_ready_paginas_e_login_dao_503(self):
        browser = self.browser()
        self.login(browser)
        self.hold_restore()

        codes = [
            browser.get(path).code for path in ("/painel/", "/painel/conta", "/painel/servidores", "/painel/login")
        ]

        assert codes == [503] * 4
        assert self.session_cookie_name() in browser.cookies  # o cookie não é apagado

    def test_7_logout_antes_do_ready_vale_e_o_id_nao_volta(self):
        browser = self.browser()
        self.login(browser)
        headers = xsrf_headers(browser)
        old_cookie = browser.cookies[self.session_cookie_name()]
        self.hold_restore()

        assert browser.post("/painel/logout", headers=headers).code == 302
        self.io_loop.run_sync(self.panel_store.start)

        replay = self.browser()
        replay.cookies[self.session_cookie_name()] = old_cookie
        assert "Entrar com Discord" in self.index_html(replay)

    def test_logout_no_desligamento_da_503_e_o_cookie_fica(self):
        browser = self.browser()
        self.login(browser)
        headers = xsrf_headers(browser)
        self.hold_restore()
        self.io_loop.run_sync(self.panel_store.start)
        self.io_loop.run_sync(self.panel_store.close)

        response = browser.post("/painel/logout", headers=headers)

        assert response.code == 503 and "reiniciando" in response.body.decode()
        assert self.session_cookie_name() in browser.cookies
        assert browser.get("/painel/").code == 503

    def test_callback_reconfere_o_desligamento_depois_do_discord(self):
        browser = self.browser()
        self.login(browser)
        old_cookie = browser.cookies[self.session_cookie_name()]
        self.hold_restore()
        self.io_loop.run_sync(self.panel_store.start)
        exchange = self.fake.exchange_code

        async def exchange_then_close(code, code_verifier):
            result = await exchange(code, code_verifier)
            await self.panel_store.close()
            return result

        self.fake.exchange_code = exchange_then_close
        _, params = self.start_login(browser)

        response = self.callback(browser, params["state"])

        assert response.code == 503
        assert (
            browser.cookies[self.session_cookie_name()] == old_cookie
        )  # nem trocou o cookie, nem revogou numa fila parada
        assert len(self.panel_store._sessions) == 1
