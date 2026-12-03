"""Sugestões das revisões do PR 294 (T-PZ-SESS-FU): repurga esperada, índices depois da carga, varredura depois de salto do relógio,
aviso de fila parada e ``hardreset`` com as sessões. Banco, relógio e sleep falsos."""

import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from empiremuse.panel.session_persistence import STUCK_WARNING_EVERY
from empiremuse.panel.sessions import SWEEP_INTERVAL_SECONDS, SessionPurgeError
from tests.support.panel_sessions import (
    FP,
    GUILDS,
    OTHER_USER,
    USER,
    BackendDown,
    Clock,
    FakeSessionBackend,
    boot,
    make_store,
    never,
    settle,
)

pytestmark = [pytest.mark.critical, pytest.mark.asyncio]


@pytest.fixture
def backend():
    return FakeSessionBackend()


@pytest.fixture
def clock():
    return Clock()


async def spin(times: int = 5) -> None:
    for _ in range(times):
        await asyncio.sleep(0)


# ---------------------------------------------------------------------------------------------- repurga (S-a, N2)


async def login_during_revoke(store, backend, *, fail_second: bool):
    """Um login do mesmo usuário enquanto o 1º delete espera o banco; ``fail_second`` faz o 2º delete (da repurga) falhar."""
    store.create_api(USER, GUILDS, FP)
    await settle(store)
    first = backend.hold["delete_users"] = asyncio.Event()
    revoking = asyncio.ensure_future(store.revoke_user(USER.id))
    await spin()
    late = store.create_api(USER, GUILDS, FP)
    del backend.hold["delete_users"]
    if (
        fail_second
    ):  # o 1º delete já está dentro do banco falso (parado no portão): só a próxima chamada, a da repurga, cai
        real = backend.delete_users

        async def repurge_fails(user_ids):
            backend.delete_users = real
            backend.calls.append("delete_users")
            raise BackendDown("repurga")

        backend.delete_users = repurge_fails
    first.set()
    return revoking, late


async def test_revoke_user_espera_o_delete_da_repurga(backend, clock):
    store = await boot(backend, clock)
    revoking, late = await login_during_revoke(store, backend, fail_second=False)

    assert await revoking == 2
    assert backend.calls.count("delete_users") == 2  # o delete da repurga já rodou quando o apagamento responde
    assert store.get_api(late, FP) is None and backend.docs == {}
    await store.close()


async def test_falha_no_delete_da_repurga_vira_falha_parcial(backend, clock):
    store = await boot(backend, clock)
    revoking, late = await login_during_revoke(store, backend, fail_second=True)

    with pytest.raises(SessionPurgeError) as raised:
        await revoking

    assert raised.value.destroyed == 2 and store.get_api(late, FP) is None
    await store.close(timeout=0.01)


async def test_login_durante_a_espera_da_repurga_tambem_sai_antes_do_retorno(backend, clock):
    store = await boot(backend, clock)
    revoking, _late = await login_during_revoke(store, backend, fail_second=False)
    second = backend.hold["delete_users"] = asyncio.Event()  # o delete da repurga para no banco
    await spin()
    later = store.create_api(USER, GUILDS, FP)  # outro login, agora durante a espera da repurga
    del backend.hold["delete_users"]
    second.set()

    assert await revoking == 3
    assert store.get_api(later, FP) is None and backend.docs == {}  # nenhuma sessão do usuário sobra no retorno
    await store.close()


async def test_logins_que_reaparecem_a_cada_repurga_esgotam_o_prazo_e_viram_falha_parcial(backend, clock, monkeypatch):
    """O prazo de 10 s do ``revoke_user`` corre no relógio do laço: aqui ele só anda quando o banco falso recebe um delete."""
    loop = asyncio.get_running_loop()
    now = [loop.time()]
    monkeypatch.setattr(loop, "time", lambda: now[0])  # sem relógio real: o tempo do laço é este número
    store = await boot(backend, clock)
    store.create_api(USER, GUILDS, FP)
    await settle(store)
    real_delete = backend.delete_users
    revoking = [True]
    logins: list[str] = []

    async def a_new_login_each_time(user_ids):
        # cada delete leva 6 s e, enquanto isso, a pessoa entra de novo; o teto faz um laço sem prazo falhar, não travar
        if revoking[0] and len(logins) < 10:
            now[0] += 6.0
            logins.append(store.create_api(USER, GUILDS, FP))
        await asyncio.sleep(0)  # como todo banco real (rede ou ``to_thread``), o delete cede o laço antes de responder
        await real_delete(user_ids)

    backend.delete_users = a_new_login_each_time

    with pytest.raises(SessionPurgeError) as raised:
        await store.revoke_user(USER.id)
    revoking[0] = False
    deletes_at_deadline = backend.calls.count("delete_users")
    await settle(store)

    assert len(logins) == 2 and raised.value.destroyed == 3  # a sessão inicial e os dois logins de antes do prazo
    assert deletes_at_deadline == 2  # o 3º delete (do último login) ficou na fila: depois do prazo não há nova espera
    assert backend.calls.count("delete_users") == 3 and store._sessions == {} and backend.docs == {}
    await store.close()


async def test_repurga_roda_de_novo_os_ouvintes(backend, clock):
    store = await boot(backend, clock)
    seen: list[str] = []
    store.add_user_listener(seen.append)
    revoking, _late = await login_during_revoke(store, backend, fail_second=False)

    await revoking

    assert seen == [USER.id, USER.id]  # os dados do login tardio também saem
    await store.close()


# ---------------------------------------------------------------------------------------------- índices depois do ready (Crivo S2)


async def test_indices_parados_nao_seguram_o_ready(backend, clock):
    backend.hold["indexes"] = gate = asyncio.Event()  # banco que não responde à criação de índices

    store = await boot(backend, clock)

    assert store.ready is True and backend.calls[:1] == ["load"]
    gate.set()
    await store.close()


# ---------------------------------------------------------------------------------------------- varredura (Crivo S3, Sentinela S3)


async def test_salto_para_tras_nao_adia_a_varredura(clock):
    store = make_store(FakeSessionBackend(), clock)
    store.detach()  # só memória: o que importa é a agenda da varredura
    old = store.create_api(USER, GUILDS, FP)
    old_hash = next(iter(store._sessions))
    clock.advance(-3600)  # o relógio voltou uma hora: a sessão ficou "no futuro"

    store.create_api(OTHER_USER, GUILDS, FP)  # qualquer escrita varre

    assert old_hash not in store._sessions and store.get_api(old, FP) is None
    clock.advance(SWEEP_INTERVAL_SECONDS - 1)
    assert store._next_sweep > clock.now  # e a agenda segue normal depois


# ---------------------------------------------------------------------------------------------- fila parada (Sentinela S4)


async def test_fila_parada_avisa_de_tempos_em_tempos_com_a_contagem(backend, clock, caplog):
    store = await boot(backend, clock)
    tokens = [store.create_api(USER, GUILDS, FP), store.create_api(OTHER_USER, GUILDS, FP)]
    await settle(store)
    backend.fail.add("delete_one")

    with caplog.at_level("WARNING"):
        for token in tokens:
            store.destroy_api(token)
        for _ in range(500):
            if backend.calls.count("delete_one") >= STUCK_WARNING_EVERY:
                break
            await asyncio.sleep(0)

    warnings = [r.getMessage() for r in caplog.records if "pendente(s) na fila" in r.getMessage()]
    assert warnings == [
        f"Sessões do painel: banco recusa há {STUCK_WARNING_EVERY} tentativas (BackendDown); 2 delete(s) pendente(s) na fila"
    ]
    backend.fail.clear()
    await settle(store)
    await store.close()


# ---------------------------------------------------------------------------------------------- hardreset (Alicerce S1)


async def test_forget_all_tira_da_memoria_e_purga_depois_do_que_ja_estava_na_fila(backend, clock):
    store = await boot(backend, clock)
    kept_out = store.create_api(USER, GUILDS, FP)
    await settle(store)
    backend.hold["insert"] = gate = asyncio.Event()
    store.create_api(OTHER_USER, GUILDS, FP)  # insert em voo
    await spin()
    pending = store.create_api(USER, GUILDS, FP)  # insert ainda na fila: cancelado

    store.forget_all()
    gate.set()
    await settle(store)

    assert store._sessions == {} and store.get_api(kept_out, FP) is None and store.get_api(pending, FP) is None
    assert backend.docs == {} and backend.calls[-2:] == ["purge", "indexes"] and backend.calls.count("insert") == 2
    await store.close()


async def test_forget_all_durante_a_carga_nao_restaura_nada(backend, clock):
    first = await boot(backend, clock)
    token = first.create_api(USER, GUILDS, FP)
    await settle(first)
    await first.close()
    gate = backend.hold["load"] = asyncio.Event()
    second = make_store(backend, clock)
    starting = asyncio.ensure_future(second.start())
    await spin()

    purging = backend.hold["purge"] = asyncio.Event()  # a purga só chega ao banco depois de a carga ler
    second.forget_all()
    gate.set()
    await starting
    assert second.get_api(token, FP) is None  # o documento lido não volta
    purging.set()
    await settle(second)

    assert second.ready and second.get_api(token, FP) is None and backend.docs == {}
    await second.close()


async def test_forget_all_no_desligamento_avisa_e_nao_enfileira_a_purga(backend, clock, caplog):
    store = await boot(backend, clock)
    store.create_api(USER, GUILDS, FP)
    await settle(store)
    await store.close()

    with caplog.at_level("WARNING"):
        store.forget_all()
    await spin()

    assert store._sessions == {} and "purge" not in backend.calls
    assert [r.getMessage() for r in caplog.records if "hardreset" in r.getMessage()] == [
        "Sessões do painel: hardreset no desligamento; 1 sessão(ões) fora da memória, purga do banco não gravada"
    ]


async def expire_when_stuck(awaitable, _timeout):
    """O vencimento do prazo sem relógio: a chamada ganha algumas voltas do laço; se não terminou, é cancelada e o prazo vence."""
    task = asyncio.ensure_future(awaitable)
    await spin()
    if task.done():
        return task.result()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    raise TimeoutError


@pytest.mark.parametrize("failure", ["error", "stall"])
async def test_indices_voltam_depois_da_purga_e_falha_neles_nao_repete_a_purga(backend, clock, caplog, failure):
    store = await boot(backend, clock, wait_for=expire_when_stuck)
    await store._index_task  # os índices da subida já passaram: só os de depois da purga contam aqui
    if failure == "error":
        backend.fail.add("indexes")
    else:
        backend.hold["indexes"] = asyncio.Event()  # banco travado: o evento nunca dispara

    with caplog.at_level("WARNING"):
        store.forget_all()
        revocation = store._persistence.delete_users([OTHER_USER.id])[0]  # entra na fila atrás da purga
        await settle(store)  # a fila andou: o prazo dos índices soltou (só voltas do laço)

    assert revocation.done.is_set() and revocation.first_ok is True
    assert backend.calls == ["load", "indexes", "purge", "indexes", "delete_users"]  # a purga não se repete
    reason = "BackendDown" if failure == "error" else "TimeoutError"
    assert [r.getMessage() for r in caplog.records if "purga" in r.getMessage()] == [
        f"Sessões do painel: índices não recriados depois da purga ({reason})"
    ]
    backend.fail.clear()
    await store.close()


async def test_hardreset_descarta_as_respostas_guardadas_da_idempotency_key(backend, clock):
    from empiremuse.api.idempotency import IdempotencyStore, Reply
    from empiremuse.api.runtime import register_user_listeners

    store = await boot(backend, clock)
    replies = IdempotencyStore(clock)
    noop = SimpleNamespace(purge_user=lambda user_id: None)
    register_user_listeners(store, SimpleNamespace(idempotency=replies, authorizer=noop, member_authorizer=noop))
    ticket = replies.claim(USER.id, "k1", "f").ticket
    replies.settle(ticket, Reply(200, {"ok": True}))

    store.forget_all()

    again = replies.claim(USER.id, "k1", "f")
    assert again.replay is None and again.ticket is not None  # o pedido roda de novo, nada de antes do reset volta
    await settle(store)
    await store.close()


async def test_close_durante_a_carga_nao_agenda_tarefas(backend, clock):
    gate = backend.hold["load"] = asyncio.Event()
    store = make_store(backend, clock)
    starting = asyncio.ensure_future(store.start(sleep=never))
    await spin()

    await store.close()
    gate.set()
    await starting

    assert store._seen_task is None and store._index_task is None and "indexes" not in backend.calls


async def test_hardreset_esquece_as_sessoes_do_painel():
    from empiremuse.utils import hardreset

    forgotten: list[bool] = []
    pool = SimpleNamespace(
        radio=SimpleNamespace(forget_all=lambda: None),
        servers=SimpleNamespace(forget_all=lambda: None),
        user_prefix_cache={},
        guild_prefix_cache={},
        panel_sessions=SimpleNamespace(forget_all=lambda: forgotten.append(True)),
    )

    hardreset._forget_memory(pool)

    assert forgotten == [True]
