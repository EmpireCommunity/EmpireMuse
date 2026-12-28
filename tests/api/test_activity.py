"""``POST /activity/sessions`` pela API de verdade (PT-01, 05, 11, 12, 18 e 20) e o contrato dela em ``docs/api/openapi.yaml``."""

import asyncio
import logging
from types import SimpleNamespace as NS
from unittest.mock import patch

import disnake
import pytest

from empiremuse.api.activity_instances import RECHECK_AFTER_S
from empiremuse.api.errors import ApiError
from empiremuse.api.limits import (
    ACTIVITY_EXCHANGES,
    ACTIVITY_EXCHANGES_WAITING,
    ACTIVITY_INSTANCE_PER_MINUTE,
    ACTIVITY_LOOKUPS_PER_MINUTE,
    ACTIVITY_SIGNED_PER_MINUTE,
    ActivityExchanges,
)
from empiremuse.panel.sessions import ACTIVITY_TTL_SECONDS, SESSION_ACTIVITY
from tests.api.helpers import SERVICE_KEY
from tests.api.support import CODE, USER, ApiTestCase, body_of, error_code
from tests.api.test_openapi_contract import SpecChecker, documented, load_spec
from tests.api.test_sessions import lista
from tests.support.activity_discord import INSTANCE, FakeDiscord, http_error
from tests.support.live_world import LiveWorld

pytestmark = pytest.mark.critical

ROUTE = "/api/v1/activity/sessions"
UID = int(USER["id"])


class ActivityCase(ApiTestCase):
    def make_pool(self):
        self.world, self.discord = LiveWorld((UID,), guild_id=1), FakeDiscord()
        self.discord.people = {INSTANCE: [USER["id"]]}
        pool = self.world.pool
        pool.bots, pool.database, pool.main_bot = [self.discord.bot()], None, self.discord.bot()
        pool.similar_songs = NS(configured=False)
        return pool

    def open(self, code=CODE, *, instance_id=INSTANCE, **extra):
        return self.api("POST", "/activity/sessions", body={"code": code, "instance_id": instance_id, **extra})

    def refused(self, response, status, code):
        assert (response.code, error_code(response)) == (status, code), response.body
        assert self.ctx.activity_store.sessions() == []


class OpeningTest(ActivityCase):
    def test_falha_na_entrada_nao_impede_a_sessao(self):
        self.world.without_player()
        with (
            patch.object(disnake, "VoiceChannel", type(self.world.channel)),
            patch("empiremuse.player.activity.join_voice", side_effect=RuntimeError) as attempt,
        ):
            response = self.open()
            assert response.code == 201
            self.io_loop.run_sync(self.wait_for_join)
        attempt.assert_awaited_once_with(self.world.player, self.world.channel)
        assert not self.world.bot.music.players

    @pytest.mark.regression
    def test_a_renovacao_na_mesma_instancia_nao_e_uma_nova_abertura(self):
        """O bot que alguém tirou voltava a cada renovação, também com a sessão antiga já vencida."""
        with patch.object(self.pool.player_control, "open_activity") as entered:
            assert self.open().code == 201
            self.advance(ACTIVITY_TTL_SECONDS + 1)
            self.oauth.identities[CODE] = USER
            assert self.open().code == 201
            entered.assert_called_once_with(1, UID)

            self.ctx.activity_store.destroy_user(USER["id"])  # o apagamento também esquece as aberturas
            self.oauth.identities[CODE] = USER
            assert self.open().code == 201
            self.discord.people["i-outra"] = [USER["id"]]
            self.oauth.identities[CODE] = USER
            assert self.open(instance_id="i-outra").code == 201
            assert entered.call_count == 3

    def test_quem_saiu_da_instancia_e_voltou_abre_de_novo(self):
        with patch.object(self.pool.player_control, "open_activity") as entered:
            assert self.open().code == 201
            self.discord.people[INSTANCE] = ["42"]  # outra pessoa segura a instância aberta
            self.advance(RECHECK_AFTER_S)
            self.io_loop.run_sync(self.ctx.activity.recheck_due)
            self.discord.people[INSTANCE] = [USER["id"]]
            self.advance(RECHECK_AFTER_S)
            self.oauth.identities[CODE] = USER
            assert self.open().code == 201

        assert entered.call_count == 2

    async def wait_for_join(self):
        await asyncio.gather(*self.world.service._tasks)

    def test_abre_a_sessao_presa_ao_servidor_da_instancia_e_nao_revoga_o_token_do_discord(self):
        response = self.open(signed_user=USER["id"])

        assert response.code == 201
        body = body_of(response)
        assert body["user"] == USER
        assert self.oauth.calls == ["exchange", "user"]
        assert self.api("GET", "/player", session=body["token"]).code == 200
        assert self.api("GET", "/account", session=body["token"]).code == 401
        [(_, session)] = self.ctx.activity_store.sessions()
        assert (session.kind, session.place.guild_id, session.place.instance_id) == (SESSION_ACTIVITY, 1, INSTANCE)

    def test_a_consulta_leva_o_id_so_no_endereco(self):
        self.open()

        [route] = self.discord.routes
        assert route.url.endswith(f"/applications/{self.pool.main_bot.application_id}/activity-instances/{INSTANCE}")
        assert INSTANCE not in route.bucket + route.path  # o que a disnake escreve num aviso de limite

    def test_a_sessao_de_um_servidor_nao_ve_a_call_de_outro(self):
        self.discord.location["guild_id"] = "2"

        state = body_of(self.api("GET", "/player", session=body_of(self.open())["token"]))

        assert state["state"] == "detached"

    def test_ids_a_mais_no_corpo_nao_mudam_nada(self):
        response = self.open(user_id="2002", guild_id="2", channel_id="7", application_id="9", kind="panel")

        assert response.code == 201
        [(_, session)] = self.ctx.activity_store.sessions()
        assert (session.user.id, session.place.guild_id) == (USER["id"], 1)

    def test_instancia_que_nao_existe_para_antes_da_troca(self):
        self.refused(self.open(instance_id="i-inventada"), 403, "activity_refused")

        assert self.oauth.calls == []

    def test_codigo_usado_de_novo_e_recusado(self):
        assert self.open().code == 201
        self.ctx.activity_store.forget_all()

        self.refused(self.open(), 403, "activity_refused")

    def test_toda_falha_de_quem_e_a_pessoa_da_a_mesma_recusa(self):
        cases = {
            "fora da instância": lambda: self.discord.people.update({INSTANCE: ["7"]}),
            "outro aplicativo": lambda: self.discord.changes.update(application_id="1"),
            "outra instância": lambda: self.discord.changes.update(instance_id="i-outra"),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.oauth.identities[CODE] = USER
                self.discord.people, self.discord.changes = {INSTANCE: [USER["id"]]}, {}
                self.ctx.activity.forget_all()
                change()
                self.refused(self.open(), 403, "activity_refused")

    def test_a_assinatura_de_outra_pessoa_e_recusada(self):
        self.refused(self.open(signed_user="2002"), 403, "activity_refused")

    def test_fora_de_um_canal_de_servidor(self):
        for location in ({"kind": "pc", "channel_id": "5"}, {"kind": "gc"}, {"kind": "pc", "guild_id": "1"}, None):
            with self.subTest(location):
                self.oauth.identities[CODE] = USER
                self.discord.location = location
                self.ctx.activity.forget_all()
                self.refused(self.open(), 403, "activity_no_server")

    def test_quem_e_banido_durante_a_troca_nao_entra(self):
        self.oauth.before_exchange = lambda: setattr(self.pool, "user_bans", lista(UID))

        self.refused(self.open(), 403, "forbidden")

    def test_o_desligamento_durante_a_troca_nao_cria_a_sessao(self):
        self.oauth.before_exchange = lambda: setattr(self.store, "_closing", True)

        self.refused(self.open(), 503, "bot_unavailable")

    def test_formato_errado_e_400_sem_nenhuma_chamada(self):
        bad_ids = ("../users", "a%2eb", "a/b", "a" * 129, "", INSTANCE + "\n", "é", 7, None)
        cases = [({"instance_id": bad}, ["instance_id"]) for bad in bad_ids]
        cases += [({"code": bad}, ["code"]) for bad in ("", "c" * 513, "é", 7, None)]
        cases += [({"signed_user": bad}, ["signed_user"]) for bad in (None, "", 1001, "1001x", "1" * 21)]
        for change, fields in cases:
            with self.subTest(change):
                body = {"code": CODE, "instance_id": INSTANCE, **change}
                response = self.api("POST", "/activity/sessions", body=body)
                self.refused(response, 400, "validation_failed")
                assert body_of(response)["error"]["fields"] == fields
        assert (self.discord.routes, self.oauth.calls) == ([], [])

    def test_o_discord_com_falha_e_502_em_cada_passo(self):
        self.discord.error = http_error(disnake.DiscordServerError, 500)
        self.refused(self.open(), 502, "discord_unavailable")
        self.discord.error = None
        self.oauth.fail_at, self.oauth.fail_status = "exchange", 401
        self.refused(self.open(), 502, "discord_unavailable")
        self.oauth.fail_at = "user"
        self.refused(self.open(), 502, "discord_unavailable")


class SwitchTest(ActivityCase):
    def features(self):
        return body_of(self.api("GET", "/meta"))["features"]

    def test_o_login_noutro_aplicativo_deixa_a_activity_desligada_com_um_erro_no_log(self):
        assert "activity" in self.features()
        self.pool.main_bot.application_id = 999

        with self.assertLogs("empiremuse.api", level="ERROR") as logs:
            self.refused(self.open(), 404, "not_found")
            self.refused(self.open(), 404, "not_found")

        assert "activity" not in self.features()
        assert len(logs.records) == 1
        assert self.discord.routes == []

    def test_antes_de_o_bot_principal_estar_pronto(self):
        self.pool.main_bot.application_id = None

        self.refused(self.open(), 503, "bot_unavailable")
        assert "activity" not in self.features()


class ActivityOffTest(ActivityCase):
    def make_activity(self, store, live_links):
        return None

    def test_desligada_nao_ha_rota_nem_feature(self):
        self.refused(self.open(), 404, "not_found")
        assert "activity" not in body_of(self.api("GET", "/meta"))["features"]


class OpeningLimitsTest(ActivityCase):
    def test_as_instancias_inventadas_nao_impedem_uma_conhecida_nem_gastam_o_balde_da_chave(self):
        assert self.open().code == 201  # conhecida pelos próximos 30 s
        for number in range(ACTIVITY_LOOKUPS_PER_MINUTE - 1):
            assert self.open(instance_id=f"i-{number}").code == 403
        lookups = len(self.discord.routes)

        beyond = self.open(instance_id="i-a-mais")
        self.oauth.identities["outro"] = USER
        known = self.open("outro")

        assert (beyond.code, error_code(beyond)) == (429, "rate_limited")
        assert len(self.discord.routes) == lookups
        assert known.code == 201
        assert not self.ctx.limits.key._hits
        assert "i-a-mais" not in self.ctx.limits.activity_instance._hits

    def test_sem_a_assinatura_dez_por_minuto_por_instancia(self):
        codes = [self.open("recusado").code for _ in range(ACTIVITY_INSTANCE_PER_MINUTE + 1)]

        assert codes == [403] * ACTIVITY_INSTANCE_PER_MINUTE + [429]

    def test_com_a_assinatura_trezentas_por_minuto_para_todos(self):
        while self.ctx.limits.activity_lookups.allow("all"):
            pass
        assert self.open(signed_user=USER["id"]).code == 201  # outro balde
        for _ in range(ACTIVITY_SIGNED_PER_MINUTE - 1):
            self.ctx.limits.activity_signed.allow("all")

        assert self.open(signed_user=USER["id"]).code == 429
        assert not self.ctx.limits.key._hits


@pytest.mark.asyncio
async def test_quatro_trocas_por_vez_vinte_na_espera_e_a_seguinte_e_recusada():
    exchanges, gate, inside = ActivityExchanges(), asyncio.Event(), []

    async def exchange():
        async with exchanges.turn():
            inside.append(1)
            await gate.wait()

    tasks = [asyncio.create_task(exchange()) for _ in range(ACTIVITY_EXCHANGES + ACTIVITY_EXCHANGES_WAITING)]
    for _ in range(3):
        await asyncio.sleep(0)
    held = len(inside)
    with pytest.raises(ApiError) as refused:
        await exchange()
    gate.set()
    await asyncio.gather(*tasks)
    await exchange()

    assert (held, refused.value.code, refused.value.status_code) == (ACTIVITY_EXCHANGES, "rate_limited", 429)
    assert len(inside) == len(tasks) + 1


class ActivityLogsTest(ActivityCase):
    def test_nenhum_segredo_nem_id_vai_ao_log_nem_no_erro_forcado(self):
        """PT-18, com o log em DEBUG."""
        with self.assertLogs(level=logging.DEBUG) as logs:
            token = body_of(self.open())["token"]
            discord_token = next(iter(self.oauth.issued))
            self.open(instance_id="i-inventada-segredo")
            self.open()  # código usado de novo
            self.ctx.activity.forget_all()
            self.discord.error = http_error(disnake.HTTPException, 400, f"/activity-instances/{INSTANCE}")
            self.open()
            self.discord.error = None
            self.oauth.identities[CODE] = USER
            with patch.object(self.ctx.activity_store, "create", side_effect=RuntimeError("falha")):
                assert self.open().code == 500
            self.io_loop.run_sync(self.ctx.activity.round)
        formatter = logging.Formatter()
        text = "\n".join(formatter.format(record) for record in logs.records)

        assert "RuntimeError" in text and "aberturas recusadas" in text
        for secret in (CODE, token, discord_token, INSTANCE, "i-inventada-segredo", SERVICE_KEY, USER["id"]):
            assert secret not in text


class ActivityContractTest(ActivityCase):
    def test_todo_status_documentado_sai_com_o_corpo_do_contrato(self):
        spec, seen = load_spec(), set()
        checker = SpecChecker(spec)

        def expect(response, status):
            assert response.code == status, response.body
            seen.add(checker.check("POST", ROUTE, response))

        expect(self.open(), 201)
        expect(self.open(), 403)
        expect(self.open(7), 400)
        expect(self.api("POST", "/activity/sessions", key="errada"), 401)
        expect(self.api("POST", "/activity/sessions", raw_body="x", headers={"Content-Type": "text/plain"}), 415)
        with patch.object(self.oauth, "exchange_activity_code", side_effect=RuntimeError("falha")):
            expect(self.open(), 500)
        self.oauth.identities[CODE], self.oauth.fail_at = USER, "user"
        expect(self.open(), 502)
        while self.ctx.limits.activity_instance.allow(INSTANCE):
            pass
        expect(self.open(), 429)
        self.pool.main_bot = NS(application_id=None)
        expect(self.open(), 503)
        self.pool.main_bot = NS(application_id=999)
        expect(self.open(), 404)

        assert seen == {item for item in documented(spec) if item[1] == ROUTE}
