"""Rotas de sessão durante a restauração (T-PZ-SESS, contrato v2 §3 e §5 testes 6, 7, 8 e 9) na API.

Antes do ``ready`` toda rota de sessão (obrigatória, opcional e o login) dá ``503 bot_unavailable``, nunca 401 (D2: o painel só
esquece o registro num 401); o ``DELETE /session`` com token de formato válido revoga e dá 204 (C5).
"""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from empiremuse.panel.session_persistence import SessionPersistence, session_key
from empiremuse.rules.erasure import ERASE_MAX_SESSION_AGE_S
from tests.api.support import USER, VERIFIER, ApiTestCase, body_of, error_code
from tests.api.test_sessions import lista
from tests.support.panel_sessions import FakeSessionBackend

pytestmark = pytest.mark.critical

UNAVAILABLE = (503, "bot_unavailable")


class NotReadyTest(ApiTestCase):
    def hold_restore(self, backend=None):
        """Liga a persistência sem rodar a carga: o store fica não ``ready`` (a subida real, parada no meio)."""
        self.backend = backend or FakeSessionBackend()
        persistence = SessionPersistence(self.backend, session_key("s" * 64, 1), source="TESTE", load_timeout_s=1)
        self.store.attach(persistence)

    def finish_restore(self):
        self.io_loop.run_sync(self.store.start)

    def test_8_antes_do_ready_rota_obrigatoria_opcional_e_login_dao_503(self):
        token = self.new_session()
        self.hold_restore()

        answers = [
            self.api("GET", "/session", session=token),
            self.api("GET", "/account", session=token),
            self.api("GET", "/session"),  # sem token: ainda 503, nunca 401
            self.login(),
            self.api("POST", "/sessions", session=token, body={"code": "c", "code_verifier": VERIFIER, "reauth": True}),
        ]

        assert [(r.code, error_code(r)) for r in answers] == [UNAVAILABLE] * len(answers)
        assert self.api("GET", "/meta").code == 200  # rota sem sessão segue de pé

    def test_8_lista_de_banidos_nao_carregada_da_503(self):
        token = self.new_session()
        self.pool.user_bans = lista(carregada=False)

        response = self.api("GET", "/session", session=token)

        assert (response.code, error_code(response)) == UNAVAILABLE

    def test_7_delete_session_antes_do_ready_revoga_e_o_token_nao_volta(self):
        keep, gone = self.new_session("1001"), self.new_session("2002")
        self.hold_restore()

        assert self.api("DELETE", "/session", session=gone).code == 204
        bad = self.api("DELETE", "/session", session="x")  # formato inválido
        assert (bad.code, error_code(bad)) == UNAVAILABLE
        self.finish_restore()

        assert self.api("GET", "/session", session=gone).code == 401
        assert self.api("GET", "/session", session=keep).code == 200

    def test_9_carga_que_falha_sobe_vazio_token_velho_401_e_login_novo_funciona(self):
        old = self.new_session()
        self.store._sessions.clear()  # a memória de antes do reinício se foi; só o banco (ilegível) restaria
        backend = FakeSessionBackend()
        backend.fail.add("load")
        self.hold_restore(backend)
        self.finish_restore()

        assert error_code(self.api("GET", "/session", session=old)) == "session_expired"
        assert self.login().code == 201

    def test_delete_session_no_desligamento_da_503_e_nao_finge_o_logout(self):
        """S-44 (regressão): depois do ``close`` o gravador parou; um logout aceito agora voltaria no reinício."""
        token = self.new_session()
        self.hold_restore()
        self.finish_restore()
        self.io_loop.run_sync(self.store.close)

        answers = [
            self.api("DELETE", "/session", session=token),
            self.api("GET", "/session", session=token),
            self.login(),
        ]

        assert [(r.code, error_code(r)) for r in answers] == [UNAVAILABLE] * 3

    def close_during_discord(self):
        """O desligamento começa enquanto a troca com o Discord está em voo (N1)."""
        exchange = self.oauth.exchange_code

        async def exchange_then_close(code, code_verifier):
            result = await exchange(code, code_verifier)
            await self.store.close()
            return result

        self.oauth.exchange_code = exchange_then_close

    def test_login_reconfere_o_desligamento_depois_do_discord(self):
        self.hold_restore()
        self.finish_restore()
        self.close_during_discord()

        login = self.login()

        assert (login.code, error_code(login)) == UNAVAILABLE
        assert self.store._sessions == {}  # nenhuma sessão criada numa fila parada

    def test_reauth_reconfere_o_desligamento_depois_do_discord(self):
        old = self.new_session()
        self.hold_restore()
        self.finish_restore()
        self.oauth.identities["codigo-reauth"] = dict(USER)  # a mesma pessoa da sessão de origem
        self.close_during_discord()  # o store está aberto quando o pedido chega; fecha durante a troca

        reauth = self.api(
            "POST", "/sessions", session=old, body={"code": "codigo-reauth", "code_verifier": VERIFIER, "reauth": True}
        )

        assert (reauth.code, error_code(reauth)) == UNAVAILABLE
        assert old_hash_alive(self.store, old)  # o token antigo não foi "revogado" numa fila parada


class SingleClockTest(ApiTestCase):
    """C3 (teste 6): o relógio do contexto não decide a recência nem as datas; só ``store.now()``."""

    def setUp(self):
        super().setUp()
        self.pool.erasure = SimpleNamespace()  # basta existir para o ``prepare`` emitir o token

    def prepare(self, token):
        return self.api("POST", "/account/erasure/prepare", session=token, body={})

    def test_6_relogio_do_contexto_diferente_nao_muda_a_recencia(self):
        token = self.new_session()
        self.clock.advance(ERASE_MAX_SESSION_AGE_S + 60)  # só o monótono anda

        assert self.prepare(token).code == 200
        self.wall.advance(ERASE_MAX_SESSION_AGE_S - 60)
        assert self.prepare(token).code == 200
        self.wall.advance(120)  # o relógio do store passa do limite
        response = self.prepare(token)
        assert (response.code, error_code(response)) == (401, "reauth_required")

    def test_6_relogio_que_volta_uma_hora_expira_a_sessao(self):
        token = self.new_session()
        self.wall.advance(-3600)

        assert error_code(self.api("GET", "/session", session=token)) == "session_expired"

    def test_6_datas_da_sessao_vem_do_relogio_do_store(self):
        created = self.wall()
        token = self.new_session()
        self.clock.advance(10_000)  # o monótono não entra na conta

        got = body_of(self.api("GET", "/session", session=token))

        assert got["authenticated_at"] == datetime.fromtimestamp(created, UTC).isoformat().replace("+00:00", "Z")


def old_hash_alive(store, token) -> bool:
    from empiremuse.panel.sessions import _api_id

    return _api_id(token) in store._sessions
