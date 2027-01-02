"""``GET /player/engines``, ``POST /player/search`` e ``POST /player/resolve``: forma, códigos e o ``ref`` que só vale para quem buscou."""

from unittest.mock import patch

import pytest

from empiremuse.player.results import Refused
from tests.api.support import ApiTestCase, body_of, error_code
from tests.api.test_openapi_contract import SpecChecker, documented, load_spec
from tests.support.audio_node import AudioNode, Listing
from tests.support.live_world import LiveWorld, tune

pytestmark = pytest.mark.critical

ENGINES, SEARCH, RESOLVE = (f"/api/v1/player/{name}" for name in ("engines", "search", "resolve"))
ME, OTHER = 1001, 2002
VIDEO = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
SPEC = load_spec()
CHECKER = SpecChecker(SPEC)


class PlayerFindTest(ApiTestCase):
    def make_pool(self):
        self.world = LiveWorld((ME, OTHER), queue=[])
        self.node = AudioNode(
            "ytsearch", "scsearch", sources=("youtube",), answers={"ytsearch": [tune("a", 0, url=VIDEO)]}
        )
        self.world.bot.music.nodes = {"n": self.node}
        self.world.pool.bots, self.world.pool.database = [], None
        self.world.pool.spotify = self.world.pool.deezer = None
        return self.world.pool

    def ask(self, method, path, body=None, *, session=None):
        kw = {} if body is None else {"body": body}
        response = self.api(method, path.removeprefix("/api/v1"), session=session or self.new_session(), **kw)
        CHECKER.check(method, path, response)
        return response

    def search(self, **fields):
        return self.ask("POST", SEARCH, {"q": "música", "engines": ["youtube"], **fields})

    def test_os_motores_a_busca_e_o_pedido_com_o_ref(self):
        mine, theirs = self.new_session(), self.new_session(user_id=str(OTHER))
        engines = body_of(self.ask("GET", ENGINES, session=mine))
        found = body_of(self.ask("POST", SEARCH, {"q": " música ", "engines": ["youtube", "soundcloud"]}, session=mine))
        ref = found["results"][0]["items"][0]["ref"]

        def order(session, key):
            body = {"items": [{"ref": ref}]}
            return self.api("POST", "/player/queue", session=session, body=body, headers={"Idempotency-Key": key})

        assert engines == [{"id": "youtube", "label": "YouTube"}, {"id": "soundcloud", "label": "SoundCloud"}]
        assert self.node.asked == ["ytsearch:música", "scsearch:música"]
        assert order(theirs, "chave-de-teste-2").code == 404
        assert body_of(order(mine, "chave-de-teste-1"))["added"] == 1
        assert self.world.player.queue[0].info["extra"]["requester"] == ME

    def test_o_corpo_ruim_e_recusado_antes_do_no(self):
        bad = [
            ({"q": "a"}, ["q"]),
            ({"q": "a" * 121}, ["q"]),
            ({"q": "a\nb"}, ["q"]),
            ({"q": VIDEO}, ["q"]),
            ({"q": 1}, ["q"]),
            ({"engines": []}, ["engines"]),
            ({"engines": ["youtube", "youtube"]}, ["engines"]),
            ({"engines": ["a", "b", "c", "d", "e"]}, ["engines"]),
            ({"engines": "youtube"}, ["engines"]),
            ({"user_id": "2"}, ["user_id"]),
        ]
        for fields, problems in bad:
            response = self.search(**fields)
            assert (response.code, body_of(response)["error"]["fields"]) == (400, problems), fields
        for body in ({}, {"url": " "}, {"url": 1}):
            assert self.ask("POST", RESOLVE, body).code == 400
        assert self.node.asked == []

    def test_o_motor_desligado_e_o_link_de_fora_sao_recusados_com_o_codigo(self):
        answers = [
            self.search(engines=["deezer"]),
            self.search(engines=["inventado"]),
            self.ask("POST", RESOLVE, {"url": "https://www.youtube.com.example.com/watch?v=dQw4w9WgXcQ"}),
            self.ask("POST", RESOLVE, {"url": VIDEO}),
        ]
        assert [(a.code, error_code(a)) for a in answers] == [
            (422, "engine_unavailable"),
            (422, "engine_unavailable"),
            (422, "url_refused"),
            (422, "no_results"),
        ]

    def test_um_link_pode_ser_musica_lista_ou_escolha(self):
        playlist = "https://www.youtube.com/playlist?list=PLabc"
        self.node.answers = {VIDEO: [tune("a", 0)], playlist: Listing("Minha lista", [tune("a", 0), tune("b", 0)])}
        answers = [body_of(self.ask("POST", RESOLVE, {"url": u})) for u in (VIDEO, playlist, f"{VIDEO}&list=PLabc")]

        assert [answer["kind"] for answer in answers] == ["track", "list", "choice_required"]
        assert (answers[1]["total"], len(answers[1]["items"])) == (2, 2)
        assert (answers[2]["track"], answers[2]["playlist"]) == (VIDEO, playlist)

    def test_a_activity_so_busca_na_call_do_servidor_dela(self):
        here, there = self.new_activity_session(guild_id=1), self.new_activity_session(guild_id=2)

        assert self.ask("GET", ENGINES, session=here).code == 200
        assert error_code(self.ask("GET", ENGINES, session=there)) == "bot_not_in_server"

    def test_a_sessao_que_acaba_durante_a_busca_nao_recebe_nada(self):
        ask = self.node.get_tracks

        async def ends(query, **kw):
            self.store.destroy_user(str(ME))
            return await ask(query, **kw)

        self.node.get_tracks = ends

        assert self.search().code == 401
        assert self.ctx.player_refs._users == {}

    def test_todo_status_documentado_e_observado(self):
        got = set()

        def call(method, path, status, **kw):
            response = self.api(method, path.removeprefix("/api/v1"), **kw)
            assert response.code == status, (path, response.body)
            got.add(CHECKER.check(method, path, response))

        for method, path, name, body in (
            ("GET", ENGINES, "engines", None),
            ("POST", SEARCH, "search", {"q": "música", "engines": ["youtube"]}),
            ("POST", RESOLVE, "resolve", {"url": f"{VIDEO}&list=PLabc"}),
        ):
            sent = {} if body is None else {"body": body}
            ok = {"session": self.new_session(), **sent}
            call(method, path, 200, **ok)
            call(method, path, 401, **sent)
            statuses = [("forbidden", 403), ("not_in_voice", 409), ("cooldown", 429), ("bot_unavailable", 503)]
            if body is not None:
                call(method, path, 400, session=self.new_session(), body={})
                call(method, path, 415, session=self.new_session(), raw_body="x")
                statuses.append(("no_results", 422))
            for code, status in statuses:
                refused = Refused(code)
                with patch.object(self.ctx.player_search, name, return_value=refused):
                    call(method, path, status, **ok)
            with patch.object(self.ctx.player_search, name, side_effect=RuntimeError("falha")):
                call(method, path, 500, **ok)

        assert {item for item in documented(SPEC) if item[1] in (ENGINES, SEARCH, RESOLVE)} == got

    def test_cada_rota_tem_o_proprio_limite(self):
        session = self.new_session()
        for method, path, body, limit in (
            ("GET", ENGINES, None, 30),
            ("POST", SEARCH, {"q": "música", "engines": ["youtube"]}, 15),
            ("POST", RESOLVE, {"url": f"{VIDEO}&list=PLabc"}, 15),
        ):
            codes = [self.ask(method, path, body, session=session).code for _ in range(limit + 1)]
            assert codes == [200] * limit + [429], path
