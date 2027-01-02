"""``GET /player`` e a abertura do ``WS /player/stream`` pela API de verdade, e o contrato (``docs/api/openapi.yaml``) dos dois."""

import asyncio
import json
from unittest.mock import patch

import pytest
import tornado.websocket
from tornado.httpclient import HTTPClientError, HTTPRequest
from tornado.testing import gen_test

from empiremuse.api.handlers_player import PlayerHandler
from empiremuse.api.limits import PLAYER_READ_PER_MINUTE
from empiremuse.api.live import CLOSE_BAD_MESSAGE
from empiremuse.player.results import Actor
from tests.api.helpers import SERVICE_KEY
from tests.api.support import ApiTestCase, body_of, error_code
from tests.api.test_openapi_contract import SpecChecker, documented, load_spec
from tests.support.live_panel import Panel
from tests.support.live_world import LiveWorld, tune

pytestmark = pytest.mark.critical

PLAYER, STREAM = "/api/v1/player", "/api/v1/player/stream"
SUB = "a" * 22
SPEC = load_spec()


class PlayerApiCase(ApiTestCase):
    def make_pool(self):
        self.world = LiveWorld((1001, 2), queue=[tune(str(n), 2) for n in range(250)])
        self.world.pool.bots, self.world.pool.database = [], None
        return self.world.pool


def detached(reason, refusal):
    return {
        "state": "detached",
        "reason": reason,
        "can_queue": refusal is None,
        "queue_refusal": refusal,
        "invite_url": None,
    }


class PlayerRouteTest(PlayerApiCase):
    def test_a_pessoa_na_call_ve_o_player_e_as_paginas_da_fila(self):
        token = self.new_session()

        first, rest = (body_of(self.api("GET", f"/player{query}", session=token)) for query in ("", "?offset=200"))

        assert (first["state"], first["track"]["id"], first["call"]["guild"]["id"]) == ("playing", "atual", "1")
        assert first["me"]["can"]["stop"] == "vote"
        assert [len(page["queue"]["items"]) for page in (first, rest)] == [200, 50]
        assert rest["queue"]["items"][0]["id"] == "200"

    def test_a_sessao_da_activity_ve_so_o_servidor_dela(self):
        here, there = self.new_activity_session(guild_id=1), self.new_activity_session(guild_id=2)

        states = [body_of(self.api("GET", "/player", session=token))["state"] for token in (here, there)]

        assert states == ["playing", "detached"]

    def test_fora_da_call_ou_com_o_gateway_fora_nao_ha_estado(self):
        mine, stranger = self.new_session(), self.new_session("3003")
        outside = body_of(self.api("GET", "/player", session=stranger))
        self.world.gateway = False

        assert outside == detached("left_call", "not_in_voice")
        assert body_of(self.api("GET", "/player", session=mine)) == detached("bot_offline", "bot_unavailable")

    def test_o_que_mudou_enquanto_o_servidor_era_lido_vale(self):
        token, settings = self.new_session(), {"djroles": []}

        async def leaves(*_, **__):
            self.world.leave(1001)
            return settings

        self.world.bot.get_data = leaves
        gone = body_of(self.api("GET", "/player", session=token))
        self.world.join(1001)

        async def erased(*_, **__):
            self.store.destroy_user("1001")
            return settings

        self.world.bot.get_data = erased
        response = self.api("GET", "/player", session=token)

        assert gone == detached("left_call", "not_in_voice")
        assert (response.code, error_code(response)) == (401, "session_expired")

    def test_a_configuracao_que_nao_chega_vira_erro_e_solta_a_trava(self):
        token, lock = self.new_session(), asyncio.Lock()

        async def hangs(*_, **__):
            async with lock:
                await asyncio.Event().wait()

        self.world.bot.get_data = hangs
        with patch("empiremuse.player.call.GUILD_DATA_DEADLINE_S", 0):
            response = self.api("GET", "/player", session=token)

        assert (response.code, error_code(response)) == (503, "bot_unavailable")
        assert not lock.locked()

    def test_o_balde_do_player_e_separado_dos_outros(self):
        token, other = self.new_session(), self.new_session("2")
        codes = [self.api("GET", "/player", session=token).code for _ in range(PLAYER_READ_PER_MINUTE + 1)]
        blocked = self.api("GET", "/player", session=token)

        assert codes == [200] * PLAYER_READ_PER_MINUTE + [429]
        assert int(blocked.headers["Retry-After"]) >= 1
        assert self.api("GET", "/player", session=other).code == 200
        assert self.api("GET", "/session", session=token).code == 200


class PlayerContractTest(PlayerApiCase):
    def test_todo_status_documentado_e_observado(self):
        token, seen = self.new_session(), set()
        checker = SpecChecker(SPEC)

        def expect(path, status, **kw):
            response = self.api("GET", path.removeprefix("/api/v1"), **kw)
            assert response.code == status, response.body
            template = path.partition("?")[0]
            if status != 200 and path.startswith(STREAM):
                assert response.headers["X-Request-ID"]
            seen.add(checker.check("GET", template, response))

        upgrade = {"Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Version": "13"}
        expect(PLAYER, 200, session=token)
        for bad in ("-1", "x", "", "1&offset=2", "123456"):
            expect(f"{PLAYER}?offset={bad}", 400, session=token)
        expect(PLAYER, 401)
        expect(STREAM, 400)
        expect(STREAM, 401, key="errada")
        expect(STREAM, 403, headers={**upgrade, "Origin": "https://painel.example.com"})
        with patch("empiremuse.api.handlers_player.resolve_call", side_effect=RuntimeError("falha")):
            expect(PLAYER, 500, session=token)
        with patch("empiremuse.api.stream.sessions_available", side_effect=RuntimeError("falha")):
            expect(STREAM, 500)
        with patch("empiremuse.api.stream.sessions_available", return_value=False):
            expect(STREAM, 503)
        with patch("empiremuse.api.base.sessions_available", return_value=False):
            expect(PLAYER, 503, session=token)
        while self.ctx.limits.player_read.allow("1001"):
            pass
        expect(PLAYER, 429, session=token)
        while self.ctx.limits.key.allow(self.ctx.keys.match(SERVICE_KEY, 0)):
            pass
        expect(STREAM, 429)

        promised = {item for item in documented(SPEC) if item[1] in (PLAYER, STREAM)}
        assert promised - seen == {("GET", STREAM, "101")}  # a abertura de verdade é o ``PlayerStreamTest``
        assert PlayerHandler.own_limit == "player_read"


class PlayerStreamTest(PlayerApiCase):
    async def connect(self, **headers):
        url = f"ws://127.0.0.1:{self.get_http_port()}{STREAM}"
        auth = {"Authorization": f"Bearer {SERVICE_KEY}", **headers}
        return await tornado.websocket.websocket_connect(HTTPRequest(url, headers=auth))

    def activity_token(self):
        return self.new_activity_session("1001")

    @gen_test
    async def test_assinar_recebe_o_snapshot_e_as_mudancas_e_sair_da_call_avisa(self):
        socket = await self.connect()
        await socket.write_message(json.dumps({"type": "subscribe", "sub": SUB, "token": self.activity_token()}))
        first = json.loads(await socket.read_message())
        self.world.player.volume = 33
        self.ctx.live_links.poke()
        second = json.loads(await socket.read_message())
        self.world.leave(1001)
        self.ctx.live_links.poke()
        third = json.loads(await socket.read_message())
        socket.close()

        assert (first["type"], first["to"], first["track"]["id"]) == ("snapshot", [SUB], "atual")
        assert (second["type"], second["modes"]["volume"]) == ("patch", 33)
        assert third == {
            "to": [SUB],
            "type": "detached",
            "reason": "left_call",
            "can_queue": False,
            "queue_refusal": "not_in_voice",
            "invite_url": None,
        }

    @gen_test
    async def test_sem_a_chave_ou_de_um_navegador_a_conexao_nao_abre(self):
        for headers, status in (({"Authorization": "Bearer errada"}, 401), ({"Origin": "http://127.0.0.1"}, 403)):
            with pytest.raises(HTTPClientError) as refused:
                await self.connect(**headers)
            assert refused.value.code == status

    @gen_test
    async def test_mensagem_ruim_ou_grande_demais_fecha_e_o_bot_segue(self):
        for message, code in (("nada", CLOSE_BAD_MESSAGE), ("x" * 1025, 1009)):
            socket = await self.connect()
            await socket.write_message(message)
            while await socket.read_message() is not None:
                pass
            assert socket.close_code == code
        assert self.ctx.live_links._links == []

    @gen_test
    async def test_a_conexao_mais_antiga_sai_acima_do_teto(self):
        first = await self.connect()
        others = [await self.connect() for _ in range(4)]

        assert await first.read_message() is None
        assert first.close_code == 1013
        assert len(self.ctx.live_links._links) == 4
        for socket in others:
            socket.close()


@pytest.mark.asyncio
async def test_every_frame_matches_the_contract():
    world = LiveWorld((1, 2, 3), requester=3, queue=[tune("b", 2)])
    panel = Panel(world.pool)
    raw = []
    send = panel.link._send
    panel.link._send = lambda text: raw.append(json.loads(text)) or send(text)
    token = panel.login(1)
    subs = [panel.open(token) for _ in range(4)]
    await panel.tick()
    await world.do.skip(Actor(1))
    world.player.paused = True
    await panel.tick()
    world.player.current = None
    panel.say(type="ping")
    await panel.tick(25)
    world.leave(1)
    await panel.tick()

    checker = SpecChecker(SPEC)
    for message in raw:
        checker.validate({"$ref": "#/components/schemas/PlayerStreamFrame"}, message)
    assert {message["type"] for message in raw} == {"snapshot", "patch", "me", "detached", "error", "ping", "pong"}
    command = {"type": "subscribe", "sub": subs[0], "token": token}
    checker.validate({"$ref": "#/components/schemas/PlayerStreamCommand"}, command)
