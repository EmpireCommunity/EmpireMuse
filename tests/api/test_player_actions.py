"""``POST /player/actions`` e ``POST /player/queue``: o mesmo serviço dos comandos, com a mesma resposta para a mesma pessoa e o mesmo
estado (PT-08), e nada do que decide vindo do corpo."""

import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from empiremuse.api.data import DataHandler
from empiremuse.api.idempotency import IdempotencyStore, IdempotencyUnknown, request_fingerprint
from empiremuse.api.player_results import DETAILS, STATUS, refusal
from empiremuse.player.refs import REF_TTL_S, REFS_PER_USER, RefStore
from empiremuse.player.results import Actor, Done, Refused, Voted
from empiremuse.player.service import track_id_of
from empiremuse.utils.music.errors import GenericError
from empiremuse.utils.music.models import LavalinkPlaylist
from empiremuse.utils.radio.jukebox_errors import Refused as RadioRefused
from tests.api.support import SERVICE_KEY, ApiTestCase, body_of, error_code
from tests.api.test_openapi_contract import SpecChecker, documented, load_spec
from tests.support.live_world import LiveWorld, tune
from tests.support.player_world import song

pytestmark = pytest.mark.critical

ACTIONS, QUEUE = "/api/v1/player/actions", "/api/v1/player/queue"
REQUESTS = "/api/v1/player/requests/{id}"
ME, OTHER = 1001, 2
SPEC = load_spec()
CHECKER = SpecChecker(SPEC)


class PlayerWriteCase(ApiTestCase):
    def make_pool(self):
        self.world = self.build()
        self.world.pool.bots, self.world.pool.database = [], None
        return self.world.pool

    def build(self, **kw):
        kw.setdefault("queue", [tune("b", OTHER), tune("c", OTHER), tune("d", ME)])
        return LiveWorld(kw.pop("people", (ME, OTHER, 3)), **{"requester": OTHER, **kw})

    def enter(self, **kw):
        """Outra call no lugar da de agora, com a mesma API."""
        self.world = self.build(**kw)
        self.pool.get_all_bots = lambda: [self.world.bot]
        self.pool.player_control = self.world.service
        self.world.bot.pool = self.world.service.pool = self.pool
        for limiter in (self.ctx.limits.player_actions, self.ctx.limits.player_queue, self.ctx.limits.player_radio):
            limiter._hits.clear()
        return self.world

    def token(self):
        self._token = getattr(self, "_token", None) or self.new_session()
        return self._token

    def act(self, op, *, session=None, headers=None, **fields):
        body = {"op": op, **fields}
        response = self.api("POST", "/player/actions", session=session or self.token(), body=body, headers=headers)
        if response.code != 404:
            CHECKER.check("POST", ACTIONS, response)
        return response

    def ask(self, *refs, key="chave-de-teste-1", session=None, **fields):
        body = {"items": [{"ref": ref} for ref in refs], **fields}
        headers = {"Idempotency-Key": key} if key else {}
        response = self.api("POST", "/player/queue", session=session or self.token(), body=body, headers=headers)
        CHECKER.check("POST", QUEUE, response)
        return response

    def refs(self, *names, user_id=ME):
        return self.ctx.player_refs.keep(user_id, [tune(name, 0) for name in names])


def seen(world):
    return {"expected_track": track_id_of(world.player)}


def fila(world):
    return {"expected_queue": world.player.queue.version}


# op -> (corpo da API, chamada no serviço)
OPS = {
    "vote_skip": (seen, lambda s, a, w: s.vote_skip(a, **seen(w))),
    "skip": (seen, lambda s, a, w: s.skip(a, **seen(w))),
    "back": (seen, lambda s, a, w: s.back(a, **seen(w))),
    "pause": (seen, lambda s, a, w: s.pause(a, **seen(w))),
    "resume": (seen, lambda s, a, w: s.resume(a, **seen(w))),
    "seek": (lambda w: {"position_ms": 9000, **seen(w)}, lambda s, a, w: s.seek(a, 9000, **seen(w))),
    "volume": (lambda w: {"value": 40}, lambda s, a, w: s.volume(a, 40)),
    "loop": (lambda w: {"mode": "queue", **seen(w)}, lambda s, a, w: s.loop(a, "queue", **seen(w))),
    "autoplay": (lambda w: {"on": True}, lambda s, a, w: s.autoplay(a, on=True)),
    "queue_jump": (
        lambda w: {"track_id": "c", **seen(w), **fila(w)},
        lambda s, a, w: s.queue_jump(a, "c", **seen(w), **fila(w)),
    ),
    "queue_remove": (lambda w: {"track_ids": ["c", "d"]}, lambda s, a, w: s.queue_remove(a, ["c", "d"])),
    "queue_move": (
        lambda w: {"track_id": "c", "before_id": "b", **fila(w)},
        lambda s, a, w: s.queue_move(a, ["c"], before_id="b", **fila(w)),
    ),
    "queue_shuffle": (fila, lambda s, a, w: s.queue_shuffle(a, **fila(w))),
    "queue_clear": (fila, lambda s, a, w: s.queue_clear(a, **fila(w))),
    "stop": (seen, lambda s, a, w: s.stop(a, **seen(w))),
}


def _alone(world):
    world.leave(OTHER)
    world.leave(3)


STATES = {
    "ninguém especial": ({}, None),
    "DJ de verdade": ({"dj_role": {ME}}, None),
    "pediu a música atual": ({"requester": ME}, None),
    "modo restrito": ({"restrict_mode": True}, None),
    "modo restrito com DJ": ({"restrict_mode": True, "movers": {ME}}, None),
    "começou o player": ({"player_creator": ME}, None),
    "sozinha": ({}, _alone),
    "fora da call": ({}, lambda world: world.leave(ME)),
    "gateway fora": ({}, lambda world: setattr(world, "gateway", False)),
    "carregando": ({"dj_role": {ME}, "locked": True}, None),
    "nada tocando": ({"current": None, "dj_role": {ME}}, None),
    "rádio 24 h": ({"radio_id": "r"}, None),
}


@patch("empiremuse.player.queue_ops.random.sample", lambda tracks, _: tracks[::-1])
class SameAnswerTest(PlayerWriteCase):
    def test_a_api_responde_o_que_o_servico_decide_para_cada_operacao_e_pessoa(self):
        for state, (setup, change) in STATES.items():
            for op, (fields, call) in OPS.items():
                direct = self.enter(**setup)
                if change:
                    change(direct)
                expected = asyncio.run(self.direct(call, direct))
                world = self.enter(**setup)
                if change:
                    change(world)

                response = self.act(op, **fields(world))

                self.same(expected, response, (state, op))
                queues = [[track.unique_id for track in room.player.queue] for room in (world, direct)]
                assert queues[0] == queues[1], (state, op)
                assert world.player.done == direct.player.done, (state, op)

    async def direct(self, call, world):
        return await call(world.service, Actor(ME, "panel"), world)

    def same(self, expected, response, where):
        body = body_of(response)
        if isinstance(expected, Refused):
            details = {name: expected.fields[name] for name in DETAILS if name in expected.fields}
            answer = (response.code, body["error"]["code"], body["error"].get("details", {}))
            assert answer == (STATUS[expected.code], expected.code, details), where
            return
        assert response.code == 200, (where, body)
        assert (body["track_id"], body["queue_version"]) == (expected.track_id, expected.queue_version), where
        if isinstance(expected, Voted):
            vote = {"action": expected.action, "votes": expected.votes, "needed": expected.needed}
            assert (body["result"], body["vote"]) == ("voted", vote), where
        else:
            assert isinstance(expected, Done) and body["result"] == "done", where
            assert ("undo" in body, body.get("dj_granted", False)) == (
                "undo" in expected.fields,
                expected.dj_granted,
            ), where


class ActionsTest(PlayerWriteCase):
    def test_a_expectativa_velha_volta_com_o_estado_de_agora(self):
        self.enter(dj_role={ME})
        track = body_of(self.act("skip", expected_track="outra"))["error"]
        queue = body_of(self.act("queue_shuffle", expected_queue="1.99"))["error"]

        assert (track["code"], track["details"]) == ("track_changed", {"track_id": "atual"})
        assert (queue["code"], queue["details"]) == (
            "queue_changed",
            {"queue_version": self.world.player.queue.version},
        )
        assert self.world.player.done == []

    def test_o_intervalo_e_o_mesmo_do_comando_e_diz_quanto_falta(self):
        self.enter(dj_role={ME})
        self.world.player.paused = False
        asyncio.run(self.world.do.pause(Actor(ME)))
        for op in ("resume", "pause", "resume"):
            assert self.act(op, expected_track="atual").code == 200

        response = self.act("pause", expected_track="atual")

        assert (response.code, error_code(response), response.headers["Retry-After"]) == (429, "cooldown", "8")

    def test_a_votacao_que_passa_e_o_desfazer(self):
        self.enter(people=(ME, OTHER))
        voted = body_of(self.act("skip", expected_track="atual"))
        self.enter(dj_role={ME})
        cleared = body_of(self.act("queue_clear", **fila(self.world)))
        undone = body_of(self.act("queue_undo", undo_id=cleared["undo"]["id"]))

        assert (voted["vote"], voted["track_id"]) == ({"action": "skip", "votes": 1, "needed": 1}, "b")
        assert (undone["added"], undone["skipped"], len(self.world.player.queue)) == (3, 0, 3)

    def test_enquanto_a_proxima_carrega_a_resposta_nao_traz_a_antiga(self):
        self.enter(dj_role={ME})

        async def loads(inter=None, force_np=False, start_paused=False):
            self.world.player.track_load_task = asyncio.get_running_loop().create_task(asyncio.sleep(0))

        self.world.player.process_next = loads

        assert body_of(self.act("skip", expected_track="atual")) == {"result": "done", "pending": True}

    def test_o_corpo_fora_do_esquema_da_op_e_recusado_e_nada_acontece(self):
        self.enter(dj_role={ME})
        bad = [
            ({}, ["op"]),
            ({"op": "queue_rotate"}, ["op"]),
            ({"op": "_guarded"}, ["op"]),
            ({"op": "skip"}, ["expected_track"]),
            ({"op": "skip", "expected_track": 1}, ["expected_track"]),
            ({"op": "skip", "expected_track": "atual", "user_id": "2"}, ["user_id"]),
            ({"op": "stop", "expected_track": None, "bot_id": 9, "guild_id": 1}, ["bot_id", "guild_id"]),
            ({"op": "skip", "expected_track": "atual", "Não é nome": 1}, ["body"]),
            ({"op": "seek", "expected_track": "atual", "position_ms": -1}, ["position_ms"]),
            ({"op": "volume", "value": True}, ["value"]),
            ({"op": "volume", "value": 1.5}, ["value"]),
            ({"op": "loop", "expected_track": "atual", "mode": ["off"]}, ["mode"]),
            ({"op": "autoplay"}, ["on"]),
            ({"op": "queue_remove", "track_ids": []}, ["track_ids"]),
            ({"op": "queue_remove", "track_ids": ["b"] * 51}, ["track_ids"]),
            ({"op": "queue_clear"}, ["expected_queue"]),
            ({"op": "queue_jump", "track_id": "c", "expected_track": "atual"}, ["expected_queue"]),
            ({"op": "radio_play", "station": "../x"}, ["station"]),
            ({"op": "radio_play", "station": "96062a7b-0601-11e8-ae97-52543be04c81", "request": 77}, ["request"]),
        ]
        for body, fields in bad:
            self.ctx.limits.player_actions._hits.clear()
            response = self.api("POST", "/player/actions", session=self.token(), body=body)
            CHECKER.check("POST", ACTIONS, response)
            assert (response.code, body_of(response)["error"]["fields"]) == (400, fields), body
        assert self.world.player.done == []

    def test_a_sessao_da_activity_age_so_no_servidor_dela(self):
        self.enter(dj_role={ME})
        here, there = self.new_activity_session(guild_id=1), self.new_activity_session(guild_id=2)

        assert error_code(self.act("pause", session=there, expected_track="atual")) == "bot_not_in_server"
        assert self.act("pause", session=here, expected_track="atual").code == 200

    def test_a_mesma_chave_nao_faz_a_acao_duas_vezes(self):
        self.enter(dj_role={ME})
        headers = {"Idempotency-Key": "chave-da-acao-1"}
        first = self.act("skip", expected_track="atual", headers=headers)
        again = self.act("skip", expected_track="atual", headers=headers)
        other = self.act("skip", expected_track="b", headers=headers)

        assert body_of(first) == body_of(again)
        assert again.headers["Idempotent-Replayed"] == "true"
        assert (other.code, error_code(other)) == (409, "conflict")
        assert self.world.player.done.count("track_end") == 1

    @pytest.mark.regression
    def test_a_mesma_chave_em_outro_servidor_nao_repete_a_resposta_do_primeiro(self):
        self.enter(dj_role={ME})
        headers = {"Idempotency-Key": "chave-da-acao-1"}
        here, there = self.new_activity_session(guild_id=1), self.new_activity_session(guild_id=2)

        first = self.act("volume", session=here, headers=headers, value=50)
        again = self.act("volume", session=here, headers=headers, value=50)
        other = self.act("volume", session=there, headers=headers, value=50)

        assert (first.code, again.headers["Idempotent-Replayed"]) == (200, "true")
        assert (other.code, error_code(other)) == (409, "conflict")

    @pytest.mark.regression
    def test_a_acao_que_falhou_no_meio_nao_e_feita_de_novo(self):
        self.enter(dj_role={ME})
        headers = {"Idempotency-Key": "chave-da-acao-1"}
        with patch.object(self.world.service, "skip", side_effect=RuntimeError("falha")):
            first = self.act("skip", expected_track="atual", headers=headers)

        again = self.act("skip", expected_track="atual", headers=headers)

        assert (first.code, again.code) == (500, 409)
        assert body_of(again)["error"]["details"] == {"reason": "unknown"} and self.world.player.done == []

    @pytest.mark.regression
    def test_voltar_aceita_a_versao_da_fila(self):
        world = self.enter(dj_role={ME})

        stale = self.act("back", expected_track="atual", expected_queue="1.99")
        right = self.act("back", expected_track="atual", **fila(world))

        assert (stale.code, error_code(stale), right.code) == (409, "queue_changed", 200)

    @pytest.mark.regression
    def test_a_votacao_de_radio_que_ja_acabou_fica_pendente(self):
        self.enter()
        opened = AsyncMock(side_effect=RadioRefused("jukebox.radio.vote.opened"))
        self.world.player.radio_mode = object()
        self.pool.radio.jukebox = SimpleNamespace(leave=opened, vote_view=lambda _: None)

        assert body_of(self.act("radio_leave"))["pending"] is True

    @pytest.mark.regression
    def test_a_votacao_de_radio_aberta_traz_o_estado_e_nao_fica_pendente(self):
        self.enter()

        class Jukebox:
            async def leave(self, member, player):
                raise RadioRefused("jukebox.radio.vote.opened")

            def vote_view(self, player):
                return SimpleNamespace(votes=1, needed=2)

        self.world.player.radio_mode = object()
        self.pool.radio.jukebox = Jukebox()

        body = body_of(self.act("radio_leave"))

        assert body == {
            "result": "voted",
            "vote": {"action": "radio_leave", "votes": 1, "needed": 2},
            "track_id": "atual",
            "queue_version": self.world.player.queue.version,
        }

    def test_as_acoes_tem_balde_proprio_e_a_radio_tem_o_dela(self):
        self.enter()
        codes = [self.act("volume", value=50).code for _ in range(21)]
        self.clock.advance(10)
        after = self.act("volume", value=50).code
        stations, uuid = [], "96062a7b-0601-11e8-ae97-52543be04c81"
        for _ in range(11):
            self.clock.advance(1.5)
            stations.append(self.radio(uuid).code)

        assert codes == [200] * 20 + [429]
        assert after == 200
        assert stations == [200] * 10 + [429]
        assert self.api("GET", "/session", session=self.token()).code == 200

    def radio(self, uuid):
        async def play(actor, station):
            assert (actor, station) == (Actor(ME, "panel"), uuid)
            return Done(None, "1.1", fields={"station": "Rádio"})

        with patch.object(self.world.service, "radio_play", play):
            response = self.act("radio_play", station=uuid)
        if response.code == 200:
            assert body_of(response) == {"result": "done", "pending": True}
        return response

    def test_a_votacao_de_radio_em_curso_nao_manda_tentar_logo(self):
        self.enter()

        class Jukebox:
            async def leave(self, member, player):
                raise RadioRefused("jukebox.radio.vote.running")

        self.world.player.radio_mode = object()
        self.pool.radio.jukebox = Jukebox()

        response = self.act("radio_leave")

        assert (response.code, error_code(response)) == (409, "busy")
        assert "Retry-After" not in response.headers

    def radio_without_player(self, *, station=None, connect=None):
        """Sem player na call; ``station`` e ``connect`` são o que falha."""
        world = self.enter(current=None, queue=[])
        world.without_player()
        world.bot.music.nodes = {}
        self.pool.radio.jukebox = SimpleNamespace(
            check_live=AsyncMock(),
            check_dj=AsyncMock(),
            find_station=AsyncMock(side_effect=station),
            play_live=AsyncMock(),
        )
        uuid = "96062a7b-0601-11e8-ae97-52543be04c81"
        node = patch("empiremuse.utils.radio.live_play.local_node", lambda bot: object())
        with node, patch("empiremuse.player.radio_ops.join_voice", AsyncMock(side_effect=connect)):
            return self.act("radio_play", station=uuid)

    @pytest.mark.regression
    def test_a_radio_que_nao_consegue_entrar_na_call_nao_fica_pendente(self):
        with self.assertLogs("empiremuse.api.handlers_player", "ERROR") as logs:
            response = self.radio_without_player(connect=GenericError("sem conexão de voz"))

        assert (response.code, error_code(response)) == (503, "bot_unavailable")
        assert "GenericError" in logs.output[0] and "sem conexão" not in "".join(logs.output)
        self.pool.radio.jukebox.play_live.assert_not_awaited()
        assert self.world.player.done == ["destroy"] and self.world.bot.music.players == {}

    def test_a_espera_depois_de_uma_estacao_nao_achada_vem_com_o_tempo(self):
        response = self.radio_without_player(station=RadioRefused("jukebox.radio.switch_wait", retry_after=4.2))

        assert (response.code, response.headers["Retry-After"]) == (429, "5")
        assert body_of(response)["error"]["details"] == {"reason": "switch"}


class QueueTest(PlayerWriteCase):
    def test_a_musica_entra_pedida_por_quem_esta_na_sessao(self):
        self.enter()
        with patch.object(self.world.service, "enqueue", wraps=self.world.service.enqueue) as enqueue:
            first = body_of(self.ask(*self.refs("x", "y")))
        assert "request" not in enqueue.call_args.kwargs  # a marca de um comando; o pedido da API tem a própria
        now = body_of(self.ask(*self.refs("z"), key="chave-de-teste-2", now=True))

        added = list(self.world.player.queue)[3:]
        assert (first["added"], first["skipped"], first["placed"], first["pending"]) == (2, 0, "queue", False)
        assert now["placed"] == "queue"  # quem não é DJ de verdade vai para o fim
        assert [track.info["extra"]["requester"] for track in added] == [ME] * 3
        assert [track.single_title for track in added] == ["Música x", "Música y", "Música z"]

    def test_a_mesma_chave_nao_poe_a_musica_duas_vezes_e_sem_chave_nada_entra(self):
        self.enter()
        refs = self.refs("x")
        first, again = self.ask(*refs), self.ask(*refs)
        missing = self.ask(*refs, key=None)

        assert body_of(first) == body_of(again)
        assert len(self.world.player.queue) == 4
        assert (missing.code, body_of(missing)["error"]["fields"]) == (400, ["idempotency_key"])

    def test_ref_de_outra_pessoa_vencido_ou_inventado_e_o_mesmo_404(self):
        self.enter()
        theirs, mine = self.refs("x", user_id=OTHER), self.refs("y")
        answers = [self.ask(*theirs), self.ask("inventado"), self.ask(*mine, *theirs)]
        self.clock.advance(REF_TTL_S)
        answers.append(self.ask(*mine))

        assert [(answer.code, error_code(answer)) for answer in answers] == [(404, "not_found")] * 4
        assert len(self.world.player.queue) == 3

    def test_o_apagamento_leva_as_musicas_achadas(self):
        mine, theirs = self.refs("x"), self.refs("y", user_id=OTHER)
        self.store.destroy_user(str(ME))
        after = (self.ctx.player_refs.get(ME, mine[0]), self.ctx.player_refs.get(OTHER, theirs[0]))
        self.store.forget_all()

        assert after[0] is None and after[1] is not None
        assert self.ctx.player_refs.get(OTHER, theirs[0]) is None

    def test_o_corpo_ruim_e_recusado(self):
        self.enter(dj_role={ME})
        ref = {"ref": self.refs("x")[0]}
        bad = [
            ({}, ["items"]),
            ({"items": []}, ["items"]),
            ({"items": [ref] * 301}, ["items"]),
            ({"items": ["x"]}, ["items"]),
            ({"items": [{**ref, "requester": 2}]}, ["items"]),
            ({"items": [ref], "requester": 2, "radio_epoch": 0}, ["radio_epoch", "requester"]),
            ({"items": [ref], "request": 77}, ["request"]),
            ({"items": [ref], "now": 1}, ["now"]),
            ({"items": [ref, ref], "now": True}, ["now"]),
            ({"items": [ref], "now": True, "replace": True, "expected_queue": "1.0"}, ["now"]),
            ({"items": [ref], "replace": True}, ["expected_queue"]),
        ]
        for body, fields in bad:
            headers = {"Idempotency-Key": "chave-de-teste-1"}
            response = self.api("POST", "/player/queue", session=self.token(), body=body, headers=headers)
            assert (response.code, body_of(response)["error"]["fields"]) == (400, fields), body
        assert len(self.world.player.queue) == 3

    def test_trocar_a_fila_e_do_dj_e_da_fila_que_ele_viu(self):
        self.enter()
        denied = self.ask(*self.refs("x"), replace=True, **fila(self.world))
        self.enter(dj_role={ME})
        stale = self.ask(*self.refs("x"), replace=True, expected_queue="1.99")
        done = body_of(self.ask(*self.refs("x"), key="chave-de-teste-3", replace=True, **fila(self.world)))

        assert (denied.code, body_of(denied)["error"]["details"]) == (403, {"reason": "not_dj"})
        assert error_code(stale) == "queue_changed"
        assert (done["added"], "undo" in done, len(self.world.player.queue)) == (1, True, 1)

    @pytest.mark.regression
    def test_a_lista_inteira_entra_num_pedido_e_o_desfazer_a_tira_inteira(self):
        world = self.enter(dj_role={ME})
        refs = self.refs(*(f"m{n}" for n in range(300)))
        done = body_of(self.ask(*refs, replace=True, **fila(world)))
        entered = [track.single_title for track in world.player.queue]
        undone = self.act("queue_undo", undo_id=done["undo"]["id"])

        assert (done["added"], done["skipped"], entered) == (300, 0, [f"Música m{n}" for n in range(300)])
        assert (undone.code, [track.unique_id for track in world.player.queue]) == (200, ["b", "c", "d"])

    @pytest.mark.regression
    def test_o_pedido_ao_dj_cujo_bot_nao_entra_na_call_diz_isso_e_nao_espera(self):
        world = self.enter()
        world.bot.get_data.return_value = {**world.bot.get_data.return_value, "queue_approval": True}
        world.guild.me.voice = world.player.channel_id = None
        with patch("empiremuse.player.enqueue.join", side_effect=GenericError("sem conexão de voz")):
            answer = self.ask(*self.refs("x"))

        assert (answer.code, error_code(answer)) == (503, "bot_unavailable")
        assert world.player.requests.items == ()

    @pytest.mark.regression
    def test_o_bot_que_nao_entra_na_call_diz_isso_e_nada_fica_na_fila(self):
        world = self.enter(current=None, queue=[])
        world.without_player()
        cog = world.bot.get_cog("Music")
        build = cog.build_player

        async def cannot_connect(*args, **kw):
            player = await build(*args, **kw)

            async def fails(*_, **__):
                raise GenericError("sem conexão de voz")

            player.connect = fails
            return player

        cog.build_player = cannot_connect
        refs = self.refs("x")
        with self.assertLogs("empiremuse.player.enqueue", "ERROR") as logs:
            first = self.ask(*refs)
        left = dict(world.bot.music.players)
        cog.build_player = build
        again = body_of(self.ask(*refs))

        assert "GenericError" in logs.output[0] and "sem conexão de voz" not in "".join(logs.output)
        assert (first.code, body_of(first)["error"]["code"]) == (503, "bot_unavailable")
        assert body_of(first)["error"]["details"] == {"reason": "join_failed"} and left == {}
        assert (again["added"], world.player.current.single_title) == (1, "Música x")

    @pytest.mark.regression
    def test_o_pedido_interrompido_enquanto_o_bot_entra_pode_ser_repetido(self):
        world = self.enter(current=None, queue=[])
        world.without_player()
        cog, enqueue = world.bot.get_cog("Music"), world.service.enqueue
        build, refs, running, connecting = cog.build_player, self.refs("x"), [], asyncio.Event()

        async def recorded(*args, **kw):
            running.append(asyncio.current_task())
            return await enqueue(*args, **kw)

        async def never_connects(*args, **kw):
            async def connect(*_, **__):
                connecting.set()
                await asyncio.Event().wait()

            player = await build(*args, **kw)
            player.connect = connect
            return player

        async def interrupted():
            """O pedido, parado enquanto o bot entra; devolve o que estava na fila nessa hora."""
            headers = {
                "Authorization": f"Bearer {SERVICE_KEY}",
                "X-EM-Session": token,
                "Content-Type": "application/json",
                "Idempotency-Key": "chave-de-teste-1",
            }
            body = json.dumps({"items": [{"ref": ref} for ref in refs]})
            asked = asyncio.ensure_future(
                self.http_client.fetch(self.get_url(QUEUE), method="POST", headers=headers, body=body)
            )
            await asyncio.wait({asked, asyncio.ensure_future(connecting.wait())}, return_when=asyncio.FIRST_COMPLETED)
            queued = len(world.player.queue)
            running[0].cancel()
            await asyncio.wait({running[0]})
            return queued

        token, cog.build_player = self.token(), never_connects
        with patch.object(world.service, "enqueue", recorded):
            queued = self.io_loop.run_sync(interrupted)
        cog.build_player = build
        again = self.ask(*refs)

        assert (queued, running[0].cancelled(), again.code) == (1, True, 200)
        assert body_of(again)["added"] == 1

    @pytest.mark.regression
    def test_o_pedido_que_comecou_a_tocar_antes_de_o_bot_cair_nao_e_feito_de_novo(self):
        world = self.enter(current=None, queue=[])
        world.guild.me.voice = world.player.channel_id = None

        async def plays_and_falls(*_):
            await world.player.process_next()
            raise GenericError("sem conexão de voz")

        refs = self.refs("x")
        with patch("empiremuse.player.enqueue.join_voice", plays_and_falls):
            first = self.ask(*refs)
        again = self.ask(*refs)

        assert (first.code, body_of(first)["pending"]) == (200, True) and body_of(again) == body_of(first)
        assert world.player.current.single_title == "Música x" and not world.player.queue

    @pytest.mark.regression
    def test_a_troca_da_fila_desfeita_pelo_bot_que_caiu_nao_oferece_desfazer(self):
        world = self.enter(current=None, queue=[song("a", 2)], dj_role={ME})
        world.guild.me.voice = world.player.channel_id = None

        async def plays_and_falls(*_):
            await world.player.process_next()
            raise GenericError("sem conexão de voz")

        with patch("empiremuse.player.enqueue.join_voice", plays_and_falls):
            answer = body_of(self.ask(*self.refs("x"), replace=True, **fila(world)))

        assert answer["pending"] is True and "undo" not in answer
        assert world.player.queue_undo is None and [track.single_title for track in world.player.queue] == ["Música a"]

    @pytest.mark.regression
    def test_o_pedido_que_parou_depois_de_mudar_a_fila_nao_e_feito_de_novo(self):
        world = self.enter(dj_role={ME})
        refs, body = self.refs("x"), {"replace": True, **fila(world)}
        with patch("empiremuse.player.enqueue.remember_undo", side_effect=RuntimeError("falha")):
            first = self.ask(*refs, **body)
        version = world.player.queue.version

        again = self.ask(*refs, **body)

        assert (first.code, again.code, error_code(again)) == (500, 409, "conflict")
        assert body_of(again)["error"]["details"] == {"reason": "unknown"}
        assert world.player.queue.version == version

    @pytest.mark.regression
    def test_a_confirmacao_de_sair_da_radio_diz_de_que_player_ela_e(self):
        world = self.enter(current=None, radio_mode=object())
        asked = body_of(self.ask(*self.refs("x")))["error"]

        assert (asked["code"], asked["details"]) == (
            "radio_confirm_required",
            {"queue_version": world.player.queue.version},
        )

    @pytest.mark.regression
    def test_a_mesma_chave_em_outro_servidor_nao_repete_o_pedido_do_primeiro(self):
        self.enter()
        refs = self.refs("x")
        here, there = self.new_activity_session(guild_id=1), self.new_activity_session(guild_id=2)

        first, other = self.ask(*refs, session=here), self.ask(*refs, session=there)

        assert (first.code, other.code, error_code(other)) == (200, 409, "conflict")

    def test_uma_falha_antes_da_fila_e_um_erro(self):
        self.enter()
        with patch.object(self.world.service, "enqueue", side_effect=RuntimeError("falha")):
            assert self.ask(*self.refs("x")).code == 500
        assert self.ask(*self.refs("x")).code == 200  # a falha não prende a chave


class RequestsTest(PlayerWriteCase):
    """Os pedidos que esperam o DJ: a pessoa da sessão é o DJ e quem pede é a pessoa 2."""

    def decide(self, request_id, body=None, **kw):
        kw.setdefault("session", self.token())
        response = self.api("POST", f"/player/requests/{request_id}", body=body or {"approve": True}, **kw)
        CHECKER.check("POST", REQUESTS, response)
        return response

    def waiting(self, *, user_id=OTHER, **kw):
        world = self.enter(**kw)
        world.bot.get_data.return_value = {**world.bot.get_data.return_value, "queue_approval": True}
        world.service.sleep = AsyncMock(side_effect=asyncio.CancelledError)  # o prazo não passa nestes testes
        asked = asyncio.run(world.service.enqueue(Actor(user_id), [tune("x", user_id)]))
        return asked.fields["request"]["id"]

    def test_o_pedido_de_quem_nao_e_dj_espera_e_aparece_so_para_ele_e_para_o_dj(self):
        self.waiting()
        mine = self.ask(*self.refs("y"))
        me = body_of(self.api("GET", "/player", session=self.token()))["me"]
        self.world.player.named_dj.add(ME)
        as_dj = body_of(self.api("GET", "/player", session=self.token()))["me"]

        answer = body_of(mine)
        assert (mine.code, answer["placed"], answer["added"], "undo" in answer) == (200, "request", 0, False)
        assert [request["id"] for request in me["requests"]] == [answer["request"]["id"]] and me["can"]["add"] == "ask"
        assert len(as_dj["requests"]) == 2 and len(self.world.player.queue) == 3

    def test_o_dj_aceita_uma_vez_so(self):
        request = self.waiting(dj_role={ME})
        first, again = self.decide(request), self.decide(request)

        assert (first.code, body_of(first)["added"]) == (200, 1)
        assert (again.code, error_code(again)) == (404, "not_found")
        assert self.world.player.queue[-1].requester == OTHER and len(self.world.player.queue) == 4

    def test_quem_nao_e_dj_nao_sabe_do_pedido_dos_outros_e_so_retira_o_seu(self):
        theirs = self.waiting()
        answers = {
            approve: [self.decide(request, {"approve": approve}).code for request in (theirs, "nao-existe")]
            for approve in (True, False)
        }
        mine = self.waiting(user_id=ME)
        denied, withdrawn = self.decide(mine), self.decide(mine, {"approve": False})

        assert answers == {True: [403, 403], False: [404, 404]}
        assert (denied.code, body_of(denied)["error"]["details"]) == (403, {"reason": "not_dj"})
        assert withdrawn.code == 200 and len(self.world.player.queue) == 3

    @pytest.mark.regression
    def test_a_mesma_chave_em_outro_servidor_nao_repete_a_decisao_do_primeiro(self):
        request = self.waiting(dj_role={ME})
        headers = {"Idempotency-Key": "chave-da-decisao-1"}
        here, there = self.new_activity_session(guild_id=1), self.new_activity_session(guild_id=2)

        first = self.decide(request, session=here, headers=headers)
        other = self.decide(request, session=there, headers=headers)

        assert (first.code, other.code, error_code(other)) == (200, 409, "conflict")

    @pytest.mark.regression
    def test_um_pedido_que_espera_o_dj_nao_diz_que_a_musica_carrega(self):
        self.waiting(current=None, queue=[], locked=True)  # outra música carrega
        answer = body_of(self.ask(*self.refs("y")))

        assert (answer["placed"], answer["pending"], answer["queue_version"]) == ("request", False, None)

    def test_o_corpo_so_diz_sim_ou_nao(self):
        request = self.waiting(dj_role={ME})
        for body, field in (({"approve": 1}, "approve"), ({"approve": True, "user_id": 2}, "user_id")):
            response = self.decide(request, body)
            assert (response.code, body_of(response)["error"]["fields"]) == (400, [field])
        assert len(self.world.player.queue) == 3


class WriteContractTest(PlayerWriteCase):
    def test_todo_status_documentado_e_observado(self):
        got = set()

        def call(path, status, **kw):
            response = self.api("POST", path.removeprefix("/api/v1").replace("{id}", "pedido"), **kw)
            assert response.code == status, response.body
            got.add(CHECKER.check("POST", path, response))

        for path, body, op in (
            (ACTIONS, {"op": "volume", "value": 50}, "volume"),
            (QUEUE, {"items": [{"ref": "x"}]}, "enqueue"),
            (REQUESTS, {"approve": False}, "request_decide"),
        ):
            self.enter()
            key = {"Idempotency-Key": f"chave-{op}"}
            if path == QUEUE:
                call(path, 404, session=self.token(), headers=key, body=body)
                body = {"items": [{"ref": self.refs("x")[0]}]}
            ok = {"session": self.token(), "body": body}
            if path == REQUESTS:
                call(path, 404, headers=key, **ok)
            if path == ACTIONS:
                call(path, 422, session=self.token(), body={"op": "volume", "value": 151})
            call(path, 400, session=self.token(), headers=key, body={})
            call(path, 401, body=body)
            call(path, 401, key="errada", body=body)
            call(path, 415, session=self.token(), raw_body="x")
            for refused, status in (("forbidden", 403), ("busy", 409), ("cooldown", 429), ("node_unavailable", 503)):

                async def refuses(*_, code=refused, **__):
                    return Refused(code, {"reason": "x", "tracks": [song("b")]})

                with patch.object(self.world.service, op, refuses):
                    call(path, status, headers=key, **ok)
            with patch.object(self.world.service, op, side_effect=RuntimeError("falha")):
                call(path, 500, headers=key, **ok)
            key = {"Idempotency-Key": f"outra-chave-{op}"}  # a de um pedido que pode ter valido fica presa
            with patch("empiremuse.api.base.sessions_available", return_value=False):
                call(path, 503, headers=key, **ok)
            done = Done("b", "1.1") if path == REQUESTS else None
            with patch.object(self.world.service, op, AsyncMock(return_value=done)) if done else nullcontext():
                call(path, 200, headers=key, **ok)

        promised = {item for item in documented(SPEC) if item[1] in (ACTIONS, QUEUE, REQUESTS)}
        assert promised == got

    def test_um_codigo_desconhecido_do_servico_e_uma_falha(self):
        async def refuses(*_, **__):
            return Refused("novo_codigo")

        with patch.object(self.world.service, "volume", refuses):
            assert self.act("volume", value=50).code == 500


@pytest.mark.regression
def test_uma_escrita_cancelada_so_prende_a_chave_se_pode_ter_gravado():
    async def run(wrote):
        store = IdempotencyStore(lambda: 0.0)
        handler = SimpleNamespace(
            _idempotency_key=lambda: "chave-de-teste-1",
            session_alive=lambda: True,
            request=SimpleNamespace(method="POST", path=QUEUE),
            session=SimpleNamespace(user=SimpleNamespace(id=str(ME))),
            ctx=SimpleNamespace(idempotency=store),
        )

        writing = asyncio.Event()

        async def work():
            writing.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(DataHandler.run_write(handler, {}, work, wrote=lambda: wrote))
        await writing.wait()
        task.cancel()
        await asyncio.wait({task})
        assert task.cancelled()
        return store.claim(str(ME), "chave-de-teste-1", request_fingerprint("POST", QUEUE, {}))

    assert asyncio.run(run(False)).ticket is not None
    with pytest.raises(IdempotencyUnknown):
        asyncio.run(run(True))


@pytest.mark.regression
def test_a_newer_search_does_not_invite_a_retry():
    waits = {
        reason: refusal(Refused("busy", {"reason": reason})).retry_after
        for reason in ("replaced", "vote_running", "timeout")
    }

    assert waits == {"replaced": None, "vote_running": None, "timeout": 1}


@pytest.mark.regression
def test_a_ref_does_not_hold_its_whole_playlist():
    songs = [
        {
            "encoded": str(n),
            "info": {
                "title": f"m{n}",
                "author": "a",
                "uri": f"https://soundcloud.com/a/{n}",
                "length": 1,
                "identifier": str(n),
                "sourceName": "soundcloud",
                "isStream": False,
            },
        }
        for n in range(5)
    ]
    data = {"playlistInfo": {"name": "Disco", "selectedTrack": -1}, "tracks": songs}
    playlist = LavalinkPlaylist(data, url="https://soundcloud.com/a/sets/disco", encoded_name="encoded", requester=1)
    refs = RefStore(lambda: 0.0)
    ids = refs.keep(1, playlist.tracks[:2])
    one, two = (refs.get(1, ref) for ref in ids)
    asked = refs.take(1, ids[:1])[0]

    assert one.playlist is two.playlist and one.playlist.tracks == [] and "tracks" not in one.playlist.data
    assert (asked.playlist_name, asked.playlist_url) == ("Disco", "https://soundcloud.com/a/sets/disco")
    assert playlist.tracks[0].playlist is playlist  # o objeto do nó, que outro pode usar, fica como estava


def test_the_oldest_refs_leave_first_and_one_person_does_not_use_the_room_of_another():
    now = [0.0]
    refs = RefStore(lambda: now[0])
    theirs = refs.keep(2, [song("a")])
    first = refs.keep(1, [song("b")])
    rest = refs.keep(1, [song(str(n)) for n in range(REFS_PER_USER)])

    assert refs.get(1, first[0]) is None
    assert refs.get(1, rest[0]).unique_id == "0"
    assert refs.get(2, theirs[0]).unique_id == "a"
    assert refs.get(1, theirs[0]) is None


def test_each_request_of_a_ref_is_its_own_song():
    refs = RefStore(lambda: 0.0)
    ref = refs.keep(7, [song("a", 0)])[0]

    one, two = refs.take(7, [ref, ref])
    one.info["extra"]["track_loops"] = 5

    assert one.unique_id != two.unique_id
    assert (two.info["extra"]["track_loops"], two.info["extra"]["requester"]) == (0, 7)
