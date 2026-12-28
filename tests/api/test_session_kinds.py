"""Tipos de sessão (PT-01): o token da Activity só vale nas rotas que declaram os dois tipos, e a loja dele é separada da do painel."""

import itertools

import pytest

from empiremuse.api.base import AUTH_SESSION
from empiremuse.api.server import API_PREFIX, build_api_app
from empiremuse.panel.sessions import (
    ACTIVITY_IDLE_SECONDS,
    ACTIVITY_SESSIONS_PER_USER,
    ACTIVITY_SESSIONS_TOTAL,
    ACTIVITY_TTL_SECONDS,
    ACTIVITY_UNCONFIRMED_SECONDS,
    SESSION_ACTIVITY,
    ActivityPlace,
    ActivitySessionStore,
    PanelUser,
    session_hash,
)
from tests.api.support import CODE, VERIFIER, ApiTestCase, FakeClock, error_code

pytestmark = pytest.mark.critical

BOTH = {
    "/player",
    "/player/stream",
    "/player/actions",
    "/player/queue",
    "/player/requests/123456789012345678",
    "/player/engines",
    "/player/search",
    "/player/resolve",
    "/player/covers/t/123456789012345678",
    "/discover/top",
    "/discover/chart",
    "/discover/similar",
    "/player/recent",
    "/player/radios",
    "/player/server-playlists",
    f"/player/server-playlists/{'a' * 32}/open",
    "/discover/mixes",
    "/discover/mixes/general",
    "/playlists",
    "/playlists/import",
    "/playlists/favorites",
    "/playlists/favorites/check",
    f"/playlists/{'a' * 16}",
    f"/playlists/{'a' * 16}/copy",
    f"/playlists/{'a' * 16}/play",
}  # as rotas que aceitam as duas sessões: lista fixa, uma rota nova não entra sozinha
WITHOUT_SESSION = {
    "/meta",
    "/health",
    "/status",
    "/activity/sessions",
}  # só a chave de serviço (ou nada): não identificam ninguém
OPTIONAL_SESSION = {"/sessions"}
METHODS = ("get", "post", "put", "patch", "delete")
# servidor, categoria, rádio, playlist, estação, tarefa, tipo de capa e conta ligada
SAMPLES = ("123456789012345678", "general", "1:2", "a" * 16, "a" * 24, "a" * 32, "t", "youtube")
PLACE = ActivityPlace(1, "i-1")


def sample_path(rule) -> str:
    """Um caminho que casa com a rota, com valores de exemplo no lugar dos parâmetros."""
    regex = rule.matcher.regex
    if regex.groups == 0:
        return regex.pattern.rstrip("$")
    head, *tail = [part.rpartition("}")[2] for part in rule.name.split("{")]
    for values in itertools.product(SAMPLES, repeat=len(tail)):
        path = head + "".join(value + rest for value, rest in zip(values, tail, strict=True))
        if regex.fullmatch(path):
            return path
    raise AssertionError(f"sem exemplo para {rule.name}")


class ActivityTokenRoutesTest(ApiTestCase):
    def rules(self):
        return list(build_api_app(self.ctx).wildcard_router.rules)

    def test_toda_rota_registrada_recusa_o_token_da_activity(self):
        token = self.new_activity_session()
        walked = set()
        for rule in self.rules():
            path = sample_path(rule).removeprefix(API_PREFIX)
            if path in WITHOUT_SESSION | OPTIONAL_SESSION | BOTH:
                continue
            assert rule.target.auth == AUTH_SESSION, path
            for method in METHODS:
                self.ctx.limits.key._hits.clear()  # a caminhada passa do limite da chave
                response = self.api(method.upper(), path, session=token)
                assert (response.code, error_code(response)) == (401, "session_expired"), (method, path)
            walked.add(path)

        assert len(walked) > 30

    def test_so_a_lista_fixa_declara_os_dois_tipos(self):
        declared = {
            sample_path(rule).removeprefix(API_PREFIX)
            for rule in self.rules()
            if SESSION_ACTIVITY in rule.target.session_kinds
        }

        assert declared == BOTH

    def test_reautenticar_com_o_token_da_activity_e_recusado(self):
        body = {"code": CODE, "code_verifier": VERIFIER, "reauth": True}

        response = self.api("POST", "/sessions", session=self.new_activity_session(), body=body)

        assert (response.code, error_code(response)) == (401, "session_expired")

    def test_apagamento_e_banimento_e_hardreset_encerram_a_sessao_da_activity(self):
        mine, other = self.new_activity_session("1001"), self.new_activity_session("2002")
        alive = lambda token: self.ctx.activity_store.get_api(token, self.fingerprint()) is not None  # noqa: E731

        self.store.destroy_user("1001")
        after_erasure = (alive(mine), alive(other))
        self.store.forget_all()

        assert after_erasure == (False, True)
        assert not alive(other)

    def fingerprint(self):
        return self.ctx.keys.match(self.settings.service_key, 0)


def user(uid="1") -> PanelUser:
    return PanelUser(uid, "u", None, None)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def store(clock):
    return ActivitySessionStore(clock)


def test_a_sessao_vale_so_para_a_chave_que_a_criou(store):
    token = store.create(user(), PLACE, "chave")

    assert store.get_api(token, "chave").place == PLACE
    assert store.get_api(token, "outra") is None
    assert token not in repr(store.__dict__)


def test_a_quarta_sessao_da_pessoa_tira_a_mais_antiga(store):
    tokens = [store.create(user(), PLACE, "k") for _ in range(ACTIVITY_SESSIONS_PER_USER + 1)]

    assert [store.get_api(token, "k") is not None for token in tokens] == [False, True, True, True]


def test_o_total_tem_teto(store):
    first = store.create(user("0"), PLACE, "k")
    for uid in range(1, ACTIVITY_SESSIONS_TOTAL + 1):
        store.create(user(str(uid)), PLACE, "k")

    assert store.get_api(first, "k") is None
    assert len(store._sessions) == ACTIVITY_SESSIONS_TOTAL


def advance_confirmed(store, clock, seconds):
    """O tempo passa com o Discord dizendo que todos seguem na instância."""
    while seconds > 0:
        step = min(seconds, ACTIVITY_UNCONFIRMED_SECONDS)
        clock.advance(step)
        seconds -= step
        for id_hash, session in store.sessions():
            store.confirm(id_hash, session)


def test_sem_conferencia_ha_mais_de_dez_minutos_a_sessao_acaba(store, clock):
    token = store.create(user(), PLACE, "k")
    clock.advance(ACTIVITY_UNCONFIRMED_SECONDS)
    assert store.get_api(token, "k") is not None
    clock.advance(1)

    assert store.get_api(token, "k") is None


def test_ociosidade_e_prazo_total(store, clock):
    idle, used = store.create(user("1"), PLACE, "k"), store.create(user("2"), PLACE, "k")
    advance_confirmed(store, clock, ACTIVITY_IDLE_SECONDS)
    assert store.get_api(used, "k") is not None
    advance_confirmed(store, clock, 1)

    assert store.get_api(idle, "k") is None
    alive = []
    hour = ACTIVITY_IDLE_SECONDS
    for seconds in (0, hour, hour, hour - 1):  # nunca ociosa: só o prazo total a tira
        advance_confirmed(store, clock, seconds)
        alive.append(store.get_api(used, "k") is not None)
    assert alive == [True, True, True, False]
    assert ACTIVITY_TTL_SECONDS == 4 * ACTIVITY_IDLE_SECONDS


def test_espiar_nao_renova_a_ociosidade(store, clock):
    token = store.create(user(), PLACE, "k")
    advance_confirmed(store, clock, ACTIVITY_IDLE_SECONDS)
    assert store.peek_api(session_hash(token), "k") is not None
    advance_confirmed(store, clock, 1)

    assert store.peek_api(session_hash(token), "k") is None
