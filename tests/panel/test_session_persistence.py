"""Sessões do painel sobrevivem ao reinício (T-PZ-SESS, contrato v2 §5): banco falso e relógio falso, sem rede nem Mongo real.

Cobre os testes 1, 2, 3 (no store), 4 (C1/T14), 5 (C2), 6 (C3, no store), 7 (C5), 9 e 10 do contrato; o 3 puro fica em
``tests/rules/test_panel_session_record.py`` e o 8 (rotas) em ``tests/api/test_session_ready.py``.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from empiremuse.panel.sessions import PanelUser, SessionPurgeError
from empiremuse.rules.user_cleanup import UserCleanupError
from tests.support.panel_sessions import (
    FP,
    GUILDS,
    OTHER_FP,
    OTHER_USER,
    USER,
    Clock,
    FakeSessionBackend,
    boot,
    make_store,
    restart,
    settle,
)

pytestmark = [pytest.mark.critical, pytest.mark.asyncio]

HOUR = 3600
MINUTE = 60
THIRD_USER = PanelUser("3003", "carol", None, None)


@pytest.fixture
def backend():
    return FakeSessionBackend()


@pytest.fixture
def clock():
    return Clock()


# ---------------------------------------------------------------------------------------------- 1. reinício


async def test_1_reinicio_mantem_sessoes_cookie_e_api_e_outra_chave_nao_ve(backend, clock):
    first = await boot(backend, clock)
    sid = first.create(USER, GUILDS, consented=True)
    token = first.create_api(OTHER_USER, GUILDS, FP, member_guild_ids=frozenset({"9"}))
    created = clock.now
    clock.advance(30)

    second = await restart(first, backend, clock)

    cookie = second.get(sid)
    assert (cookie.user, cookie.guilds) == (USER, GUILDS)
    assert cookie.consented_at == pytest.approx(created, abs=0.01)
    api = second.get_api(token, FP)
    assert api.user == OTHER_USER and api.member_guild_ids == frozenset({"9"})
    assert second.get_api(token, OTHER_FP) is None  # outra chave de serviço = ausente
    assert second.get(token) is None and second.get_api(sid, FP) is None  # um tipo nunca vale pelo outro
    await second.close()


# ---------------------------------------------------------------------------------------------- 2. vencidas


async def test_2_ociosidade_conta_o_tempo_fora_do_ar(backend, clock):
    first = await boot(backend, clock)
    token = first.create_api(USER, GUILDS, FP)
    await settle(first)
    await first.close()
    clock.advance(61 * MINUTE)  # bot desligado mais que a ociosidade (D4)

    second = await boot(backend, clock)
    await settle(second)

    assert second.get_api(token, FP) is None
    assert backend.docs == {}  # vencida = descartada E apagada
    await second.close()


async def test_2_ttl_vence_mesmo_com_atividade(backend, clock):
    first = await boot(backend, clock, ttl_hours=1)
    token = first.create_api(USER, GUILDS, FP)
    clock.advance(50 * MINUTE)
    assert first.get_api(token, FP) is not None
    first.flush_last_seen()  # last_seen fresco no banco
    clock.advance(11 * MINUTE)

    second = await restart(first, backend, clock, ttl_hours=1)

    assert second.get_api(token, FP) is None
    await second.close()


async def test_2_ttl_reduzido_entre_subidas_vale_o_atual(backend, clock):
    first = await boot(backend, clock, ttl_hours=12)
    token = first.create_api(USER, GUILDS, FP)
    clock.advance(119 * MINUTE)
    first.get_api(token, FP)
    first.flush_last_seen()
    clock.advance(2 * MINUTE)

    second = await restart(first, backend, clock, ttl_hours=1)

    assert second.get_api(token, FP) is None
    await second.close()


# ---------------------------------------------------------------------------------------------- 3. C4 e C6 no store


async def test_3_documento_adulterado_sai_e_os_bons_ficam(backend, clock):
    first = await boot(backend, clock)
    good = first.create_api(USER, GUILDS, FP)
    bad = first.create_api(OTHER_USER, GUILDS, FP)
    await settle(first)
    await first.close()
    bad_id = next(k for k, v in backend.docs.items() if v["user"]["id"] == OTHER_USER.id)
    backend.docs[bad_id]["user"]["id"] = USER.id  # tomar a sessão de outro usuário

    second = await boot(backend, clock)
    await settle(second)

    assert second.get_api(good, FP) is not None and second.get_api(bad, FP) is None
    assert bad_id not in backend.docs and len(backend.docs) == 1
    await second.close()


@pytest.mark.parametrize("change", [{"epoch": 2}, {"secret": "outro-segredo".ljust(64, "y")}])
async def test_3_c6_epoca_ou_segredo_trocado_desloga_todos(backend, clock, change):
    first = await boot(backend, clock)
    tokens = [first.create_api(USER, GUILDS, FP), first.create(OTHER_USER, GUILDS)]

    second = await restart(first, backend, clock, **change)
    await settle(second)

    assert second.get_api(tokens[0], FP) is None and second.get(tokens[1]) is None
    assert backend.docs == {}
    await second.close()


# ---------------------------------------------------------------------------------------------- 4. C1 / T14


async def test_4_logout_entre_a_fotografia_do_lote_e_a_gravacao(backend, clock):
    first = await boot(backend, clock)
    token = first.create_api(USER, GUILDS, FP)
    await settle(first)
    clock.advance(10)
    first.get_api(token, FP)
    assert first.flush_last_seen() == 1  # replace na fila (fotografia tirada)
    first.destroy_api(token)  # logout antes do gravador rodar

    second = await restart(first, backend, clock)

    assert second.get_api(token, FP) is None and backend.docs == {}
    await second.close()


async def test_4_replace_em_voo_seguido_de_delete_nao_ressuscita(backend, clock):
    first = await boot(backend, clock)
    token = first.create_api(USER, GUILDS, FP)
    await settle(first)
    gate = backend.hold["replace"] = asyncio.Event()
    clock.advance(10)
    first.get_api(token, FP)
    first.flush_last_seen()
    for _ in range(3):
        await asyncio.sleep(0)  # o replace começou e está parado no banco
    first.destroy_api(token)
    gate.set()

    second = await restart(first, backend, clock)

    assert second.get_api(token, FP) is None and backend.docs == {}
    assert backend.calls.index("replace") < backend.calls.index("delete_one")  # a ordem da fila é a do banco
    await second.close()


async def test_4_falha_tenta_de_novo_sem_furar_a_fila(backend, clock):
    store = await boot(backend, clock)
    old = store.create_api(USER, GUILDS, FP)
    await settle(store)
    backend.fail.add("delete_one")
    store.destroy_api(old)  # o delete falha e é tentado de novo…
    for _ in range(5):
        await asyncio.sleep(0)
    new = store.create_api(OTHER_USER, GUILDS, FP)  # …e o insert seguinte espera a vez dele
    for _ in range(5):
        await asyncio.sleep(0)
    assert "insert" not in backend.calls[backend.calls.index("delete_one") :]
    backend.fail.clear()
    await settle(store)

    assert backend.calls.count("delete_one") >= 2
    assert [doc["user"]["id"] for doc in backend.docs.values()] == [OTHER_USER.id]
    assert store.get_api(new, FP) is not None
    await store.close()


# ---------------------------------------------------------------------------------------------- 5. C2


async def test_5_revoke_user_apaga_o_que_so_existe_no_banco(backend, clock):
    other_instance = await boot(backend, clock)
    other_instance.create_api(USER, GUILDS, FP)  # documento de outra instância (fora desta memória)
    await settle(other_instance)
    store = await boot(FakeSessionBackend(), clock)  # memória vazia…
    store._persistence.writer._backend = backend  # …mas o mesmo banco

    assert await store.revoke_user(USER.id) == 0
    assert backend.docs == {}
    await store.close()
    await other_instance.close()


async def test_5_delete_que_falha_vira_falha_parcial_e_e_tentado_de_novo(backend, clock):
    store = await boot(backend, clock)
    store.create_api(USER, GUILDS, FP)
    await settle(store)
    backend.fail.add("delete_users")

    with pytest.raises(SessionPurgeError) as raised:
        await store.revoke_user(USER.id)

    assert raised.value.destroyed == 1 and isinstance(raised.value, UserCleanupError)
    backend.fail.clear()
    await settle(store)
    assert backend.docs == {}
    await store.close()


async def test_5_apagamento_e_ban_reportam_o_delete_que_falha(backend, clock, monkeypatch):
    from empiremuse.utils.erasure import ErasureService
    from empiremuse.utils.user_ban import UserBans

    monkeypatch.setattr("empiremuse.panel.sessions.REVOKE_USER_TIMEOUT_S", 0.05)  # o 2º espera atrás do 1º, que não sai

    store = await boot(backend, clock)
    store.create_api(USER, GUILDS, FP)
    await settle(store)
    pool = SimpleNamespace(panel_sessions=store)
    backend.fail.add("delete_users")

    erase = await ErasureService(pool, rpc_closer=lambda user_id: 0)._close_connections(int(USER.id))
    failed = await UserBans(pool, rpc_closer=lambda user_id, reason: True)._cut_access(int(USER.id))

    assert (erase.count, erase.ok) == (1, False)  # o apagamento vira PARTIAL
    assert failed == ("panel_sessions",)  # o ban também avisa o dono
    backend.fail.clear()
    await settle(store)
    assert backend.docs == {}
    await store.close()


async def test_5_lista_de_banidos_carregada_apaga_as_sessoes_deles(backend, clock):
    store = await boot(backend, clock)
    banned = store.create_api(USER, GUILDS, FP)
    kept = store.create_api(OTHER_USER, GUILDS, FP)
    await settle(store)

    assert store.purge_banned([int(USER.id)]) == 1
    await settle(store)

    assert store.get_api(banned, FP) is None and store.get_api(kept, FP) is not None
    assert [doc["user"]["id"] for doc in backend.docs.values()] == [OTHER_USER.id]
    await store.close()


async def test_5_banido_nao_volta_na_carga(backend, clock):
    first = await boot(backend, clock)
    token = first.create_api(USER, GUILDS, FP)

    second = await restart(first, backend, clock, is_blocked=lambda user_id: user_id == USER.id)
    await settle(second)

    assert second.get_api(token, FP) is None and backend.docs == {}
    await second.close()


# ---------------------------------------------------------------------------------------------- 6. C3


async def test_6_salto_de_menos_uma_hora_expira_a_sessao(backend, clock):
    store = await boot(backend, clock)
    token = store.create_api(USER, GUILDS, FP)
    clock.advance(-HOUR)

    assert store.get_api(token, FP) is None
    await store.close()


async def test_6_restauracao_recusa_documento_do_futuro(backend, clock):
    first = await boot(backend, clock)
    token = first.create_api(USER, GUILDS, FP)
    clock.advance(-2 * MINUTE)

    second = await restart(first, backend, clock)

    assert second.get_api(token, FP) is None
    await second.close()


# ---------------------------------------------------------------------------------------------- 7. C5


async def test_7_revogacoes_antes_do_ready_nao_voltam_depois_da_carga(backend, clock):
    first = await boot(backend, clock)
    sid = first.create(USER, GUILDS)
    token = first.create_api(USER, GUILDS, FP)
    other = first.create_api(OTHER_USER, GUILDS, FP)
    kept = first.create_api(THIRD_USER, GUILDS, FP)
    await settle(first)
    await first.close()
    gate = backend.hold["load"] = asyncio.Event()
    second = make_store(backend, clock)
    starting = asyncio.ensure_future(second.start())
    for _ in range(3):
        await asyncio.sleep(0)
    assert second.ready is False

    second.destroy(sid)  # logout legado
    second.destroy_api(token)  # DELETE /session
    revoking = asyncio.ensure_future(second.revoke_user(OTHER_USER.id))  # apagamento ou ban: o delete no banco já vai
    gate.set()
    await starting
    assert await revoking == 0
    await settle(second)

    assert second.ready is True
    assert second.get(sid) is None and second.get_api(token, FP) is None and second.get_api(other, FP) is None
    assert second.get_api(kept, FP) is not None
    assert [doc["user"]["id"] for doc in backend.docs.values()] == [THIRD_USER.id]
    await second.close()


# ---------------------------------------------------------------------------------------------- 9. carga ilegível


@pytest.mark.parametrize("failure", ["error", "timeout"])
async def test_9_carga_ilegivel_ou_lenta_sobe_vazio_e_login_novo_funciona(backend, clock, failure, monkeypatch):
    monkeypatch.setattr("empiremuse.panel.session_persistence.LOAD_TIMEOUT_FLOOR_S", 0.01)
    first = await boot(backend, clock)
    old = first.create_api(USER, GUILDS, FP)
    await settle(first)
    await first.close()
    if failure == "error":
        backend.fail.add("load")
    else:
        backend.load_hangs = True

    loads_before = backend.calls.count("load")
    second = await boot(backend, clock, load_timeout_s=0.01)

    assert second.ready is True and second.get_api(old, FP) is None
    new = second.create_api(USER, GUILDS, FP)
    await settle(second)
    assert second.get_api(new, FP) is not None and len(backend.docs) == 2
    assert backend.calls.count("load") == loads_before + 1  # sem nova tentativa de carga
    await second.close()


# ---------------------------------------------------------------------------------------------- 10. nada cru no banco


async def test_10_o_banco_nunca_tem_token_nem_id_cru(backend, clock):
    store = await boot(backend, clock)
    sid = store.create(USER, GUILDS)
    token = store.create_api(USER, GUILDS, FP)
    await settle(store)

    dumped = json.dumps(list(backend.docs.values()), default=str)
    assert sid not in dumped and token not in dumped
    assert all({"_id", "mac", "expires_at"} <= set(doc) for doc in backend.docs.values())
    await store.close()


# ---------------------------------------------------------------------------------------------- logout e desligamento


async def test_flush_revocations_espera_o_delete_com_prazo(backend, clock):
    store = await boot(backend, clock)
    token = store.create_api(USER, GUILDS, FP)
    await settle(store)

    assert await store.flush_revocations(store.destroy_api(token)) is True and backend.docs == {}
    gate = backend.hold["delete_one"] = asyncio.Event()
    op = store.destroy_api(store.create_api(USER, GUILDS, FP))
    assert await store.flush_revocations(op, timeout=0.01) is False  # a resposta do logout não espera para sempre
    gate.set()
    await settle(store)
    await store.close()


async def test_flush_revocations_espera_so_o_proprio_delete(backend, clock):
    store = await boot(backend, clock)
    token = store.create_api(USER, GUILDS, FP)
    store.create_api(OTHER_USER, GUILDS, FP)
    await settle(store)
    backend.hold["delete_users"] = gate = asyncio.Event()

    op = store.destroy_api(token)
    store.destroy_user(OTHER_USER.id)  # outro delete, depois do meu na fila, parado no banco

    assert await store.flush_revocations(op, timeout=1) is True  # não espera o delete dos outros
    gate.set()
    await settle(store)
    await store.close()


async def test_flush_revocations_sem_delete_ou_sem_persistencia(backend, clock):
    store = await boot(backend, clock)

    assert await store.flush_revocations(None) is True
    assert await store.flush_revocations(store.destroy_api(None)) is True
    await store.close()


async def test_close_grava_o_ultimo_lote_e_conta_o_que_ficou(backend, clock, caplog):
    store = await boot(backend, clock)
    token = store.create_api(USER, GUILDS, FP)
    await settle(store)
    clock.advance(30)
    store.get_api(token, FP)
    gate = backend.hold["replace"] = asyncio.Event()

    with caplog.at_level("WARNING"):
        left = await store.close(timeout=0.01)

    assert left == 1 and "1 gravação(ões) pendente(s)" in caplog.text
    gate.set()


# ---------------------------------------------------------------------------------------------- desligamento (S-44)


async def test_close_poe_o_store_em_desligamento_e_as_rotas_de_sessao_param(backend, clock):
    from empiremuse.panel.sessions import sessions_available

    store = await boot(backend, clock)
    store.create_api(USER, GUILDS, FP)
    await settle(store)
    assert sessions_available(store, None) is True

    await store.close()

    assert store.closing is True and sessions_available(store, None) is False


async def test_revoke_user_no_desligamento_reporta_parcial_na_hora(backend, clock):
    store = await boot(backend, clock)
    store.create_api(USER, GUILDS, FP)
    await settle(store)
    await store.close()

    with pytest.raises(SessionPurgeError) as raised:
        await asyncio.wait_for(store.revoke_user(USER.id), 1)  # nunca os 10 s de espera por um gravador parado

    assert raised.value.destroyed == 1


# ---------------------------------------------------------------------------------------------- lote e banidos


async def test_lote_de_last_seen_que_falha_nao_derruba_o_laco(backend, clock, caplog):
    store = make_store(backend, clock)
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("detalhe que não pode ir ao log")
        return 0

    store.flush_last_seen = flaky
    ticks = 0

    async def three_ticks(_seconds):
        nonlocal ticks
        ticks += 1
        if ticks > 2:
            await asyncio.Event().wait()

    with caplog.at_level("WARNING"):
        await store.start(sleep=three_ticks)
        for _ in range(5):
            await asyncio.sleep(0)

    assert len(calls) == 2  # a falha do 1º lote não parou o 2º
    assert "RuntimeError" in caplog.text and "detalhe" not in caplog.text
    await store.close()


async def test_banidos_carregados_durante_a_carga_nao_voltam(backend, clock):
    first = await boot(backend, clock)
    token = first.create_api(USER, GUILDS, FP)
    await settle(first)
    await first.close()
    gate = backend.hold["load"] = asyncio.Event()
    second = make_store(backend, clock)  # sem filtro de banidos: a lista ainda não tinha carregado na subida
    starting = asyncio.ensure_future(second.start())
    for _ in range(3):
        await asyncio.sleep(0)

    held = backend.hold["delete_users"] = asyncio.Event()  # o delete no banco só sai depois da leitura
    second.purge_banned([int(USER.id)])  # a lista carrega no meio da carga das sessões
    gate.set()
    await starting
    assert second.get_api(token, FP) is None  # o documento lido não volta: o filtro da carga já o tira
    held.set()
    await settle(second)

    assert second.get_api(token, FP) is None and backend.docs == {}
    await second.close()


async def test_login_durante_a_espera_do_revoke_user_nao_sobrevive(backend, clock):
    store = await boot(backend, clock)
    store.create_api(USER, GUILDS, FP)
    await settle(store)
    gate = backend.hold["delete_users"] = asyncio.Event()

    revoking = asyncio.ensure_future(store.revoke_user(USER.id))
    for _ in range(3):
        await asyncio.sleep(0)
    late = store.create_api(USER, GUILDS, FP)  # login do mesmo usuário enquanto o delete espera o banco
    del backend.hold["delete_users"]
    gate.set()
    assert await revoking == 2
    await settle(store)

    assert store.get_api(late, FP) is None and backend.docs == {}
    await store.close()
