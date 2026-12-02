"""Adaptadores e ligação da persistência das sessões (T-PZ-SESS, contrato v2 §1, §2 purga e §5 testes 5 e 10).

Arquivo local de verdade num ``tmp_path`` (modos, link recusado, delete que apaga, ``replace`` sem upsert); o Mongo por uma coleção
falsa que registra as chamadas; e ``ensure_panel_state`` ligando ou não a persistência conforme a configuração (D1).
"""

import asyncio
import os
import stat
from types import SimpleNamespace

import pytest

from empiremuse.panel.session_persistence import (
    LOAD_LIMIT,
    FileSessionBackend,
    MongoSessionBackend,
    purge_with_retry,
)
from empiremuse.panel.settings import PanelConfigError, load_session_limits
from empiremuse.panel.state import SessionSecret, ensure_panel_state
from tests.support.panel_sessions import FP, GUILDS, USER, Clock, FakeSessionBackend, no_wait

pytestmark = pytest.mark.critical


def doc(doc_id: str, user_id: str = "1001", last_seen: int = 1) -> dict:
    return {"_id": doc_id, "user": {"id": user_id}, "last_seen_ms": last_seen, "mac": "m"}


# ---------------------------------------------------------------------------------------------- arquivo local


@pytest.mark.asyncio
async def test_10_arquivo_local_nasce_0600_numa_pasta_0700(tmp_path):
    backend = FileSessionBackend(tmp_path / "panel_sessions")

    await backend.insert(doc("a"))

    assert stat.S_IMODE(os.stat(backend.path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(tmp_path / "panel_sessions").st_mode) == 0o700
    assert [d["_id"] for d in await FileSessionBackend(tmp_path / "panel_sessions").load(10)] == ["a"]


@pytest.mark.asyncio
async def test_10_link_no_lugar_do_arquivo_e_recusado(tmp_path):
    folder = tmp_path / "panel_sessions"
    folder.mkdir(mode=0o700)
    target = tmp_path / "alvo.json"
    target.write_text("[]")
    (folder / "panel_sessions.json").symlink_to(target)
    backend = FileSessionBackend(folder)

    with pytest.raises(OSError):
        await backend.load(10)
    with pytest.raises(OSError):
        await backend.insert(doc("a"))
    assert target.read_text() == "[]"  # nada gravado pelo link


@pytest.mark.asyncio
async def test_10_pasta_que_e_link_e_recusada(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "panel_sessions").symlink_to(real)

    with pytest.raises(OSError):
        await FileSessionBackend(tmp_path / "panel_sessions").load(10)


@pytest.mark.asyncio
async def test_5_local_apaga_de_fato_e_replace_nao_recria(tmp_path):
    backend = FileSessionBackend(tmp_path / "s")
    for item in (doc("a", "1"), doc("b", "1"), doc("c", "2")):
        await backend.insert(item)
    await backend.insert(doc("a", "9"))  # _id repetido: não sobrescreve

    await backend.delete_users(["1"])
    await backend.replace(doc("a", "1"))  # o apagado não volta
    await backend.replace({**doc("c", "2"), "last_seen_ms": 5, "expires_at": "fora do arquivo"})
    await backend.delete_one("nao-existe")

    reread = await FileSessionBackend(tmp_path / "s").load(10)
    assert reread == [doc("c", "2", 5)]


@pytest.mark.asyncio
async def test_local_carga_corta_o_que_passa_do_teto_e_purga_apaga_o_arquivo(tmp_path):
    backend = FileSessionBackend(tmp_path / "s")
    for i in range(3):
        await backend.insert(doc(f"d{i}", last_seen=i))

    assert [d["_id"] for d in await backend.load(2)] == ["d2", "d1"]
    assert [d["_id"] for d in await FileSessionBackend(tmp_path / "s").load(10)] == ["d2", "d1"]  # d0 saiu do arquivo
    await backend.purge()
    assert not backend.path.exists()


@pytest.mark.asyncio
async def test_local_arquivo_ilegivel_comeca_vazio(tmp_path):
    folder = tmp_path / "s"
    folder.mkdir(mode=0o700)
    (folder / "panel_sessions.json").write_text("{não é json")

    assert await FileSessionBackend(folder).load(10) == []


# ---------------------------------------------------------------------------------------------- Mongo


class FakeCursor:
    def __init__(self, docs, calls):
        self.docs, self.calls = docs, calls

    def sort(self, *args):
        self.calls.append(("sort", args))
        return self

    def limit(self, n):
        self.calls.append(("limit", n))
        return self

    def max_time_ms(self, ms):
        self.calls.append(("max_time_ms", ms))
        return self

    async def to_list(self, length):
        return list(self.docs)


class FakeCollection:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        async def record(*args, **kwargs):
            self.calls.append((name, args, kwargs))

        return record

    def find(self, query, projection):
        self.calls.append(("find", (query, projection), {}))
        return FakeCursor([doc("x")], self.calls)


@pytest.mark.asyncio
async def test_mongo_replace_nunca_faz_upsert_e_a_carga_tem_teto_e_prazo():
    collection = FakeCollection()
    backend = MongoSessionBackend(collection, timeout_s=30)

    await backend.ensure_indexes()
    await backend.insert(doc("a"))
    await backend.replace(doc("a"))
    await backend.delete_one("a")
    await backend.delete_users(["1", "2"])
    loaded = await backend.load(LOAD_LIMIT)
    await backend.purge()

    calls = {c[0]: (c[1], c[2]) for c in collection.calls if len(c) == 3}
    assert calls["replace_one"][1] == {"upsert": False}
    assert calls["delete_many"][0] == ({"user.id": {"$in": ["1", "2"]}},)
    assert "expires_at" not in calls["find"][0][1] and calls["find"][0][1]["mac"] is True
    assert ("limit", LOAD_LIMIT) in collection.calls and ("max_time_ms", 24000) in collection.calls
    assert ("sort", ("last_seen_ms", -1)) in collection.calls
    assert [c for c in collection.calls if c[0] == "create_index"][1][2] == {"expireAfterSeconds": 0}
    assert loaded == [doc("x")] and "drop" in calls


# ---------------------------------------------------------------------------------------------- ligação (D1, purga)


class FakeMongoDatabase:
    def __init__(self):
        self.collection = FakeCollection()

    def panel_sessions_collection(self):
        return self.collection


def pool_with_db():
    return SimpleNamespace(database=FakeMongoDatabase(), config={"MONGO_TIMEOUT": 5}, loop=None)


@pytest.mark.asyncio
async def test_d1_liga_so_com_segredo_persistente_e_sobe_pela_carga():
    pool = pool_with_db()
    limits = load_session_limits({})

    store = ensure_panel_state(
        pool, limits, session_secret=SessionSecret("EXTERNAL_PANEL_SIGNING_SECRET", "s" * 64)
    ).session_store

    assert store.persistent and store.ready is False
    await asyncio.gather(*pool.panel_session_tasks)
    assert store.ready is True
    assert [c[0] for c in pool.database.collection.calls][:3] == ["create_index"] * 3
    await store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("secret", [None, SessionSecret("PANEL_COOKIE_SECRET", "")])
async def test_d1_sem_segredo_persistente_fica_so_em_memoria(secret):
    pool = pool_with_db()

    store = ensure_panel_state(pool, load_session_limits({}), session_secret=secret).session_store

    assert not store.persistent and store.ready is True


@pytest.mark.asyncio
async def test_sem_banco_fica_so_em_memoria():
    pool = SimpleNamespace(database=None)

    store = ensure_panel_state(pool, load_session_limits({}), session_secret=SessionSecret("X", "s" * 64)).session_store

    assert not store.persistent and store.ready is True


@pytest.mark.asyncio
async def test_persist_false_apaga_a_colecao():
    pool = pool_with_db()

    store = ensure_panel_state(
        pool, load_session_limits({"PANEL_SESSION_PERSIST": "false"}), session_secret=SessionSecret("X", "s" * 64)
    ).session_store
    await asyncio.gather(*pool.panel_session_tasks)

    assert not store.persistent and store.ready is True
    assert [c[0] for c in pool.database.collection.calls] == ["drop"]


@pytest.mark.asyncio
async def test_purga_com_banco_fora_tenta_de_novo_e_avisa(caplog):
    backend = FakeSessionBackend()
    backend.fail.add("purge")

    with caplog.at_level("WARNING"):
        assert await purge_with_retry(backend, sleep=no_wait) is False

    assert backend.calls.count("purge") == 5 and "purga não concluída" in caplog.text
    backend.fail.clear()
    assert await purge_with_retry(backend, sleep=no_wait) is True


def test_painel_generico_so_persiste_com_cookie_secret_definido():
    from empiremuse import panel
    from tests.panel.helpers import https_config, load_settings

    defined = load_settings(https_config())
    generated = load_settings(https_config(PANEL_COOKIE_SECRET=""))

    assert defined.cookie_secret_defined is True and generated.cookie_secret_defined is False
    pool = SimpleNamespace(bots=[], database=None)
    app = panel.build_panel_app(pool, defined)
    assert app.settings["account_erase_service"]._clock == pool.panel_sessions.now  # C3: o relógio do store


@pytest.mark.parametrize(
    ("config", "expected"),
    [({}, (True, 1)), ({"PANEL_SESSION_PERSIST": False, "PANEL_SESSION_EPOCH": "7"}, (False, 7))],
)
def test_configuracao_da_persistencia(config, expected):
    limits = load_session_limits(config)

    assert (limits.session_persist, limits.session_epoch) == expected


@pytest.mark.parametrize("config", [{"PANEL_SESSION_EPOCH": 0}, {"PANEL_SESSION_PERSIST": "talvez"}])
def test_configuracao_invalida_da_persistencia(config):
    with pytest.raises(PanelConfigError):
        load_session_limits(config)


@pytest.mark.asyncio
async def test_store_sem_laco_volta_a_so_memoria(monkeypatch):
    from empiremuse.panel.sessions import SessionStore
    from empiremuse.panel.state import _configure_persistence

    def no_loop():
        raise RuntimeError("sem laço")

    monkeypatch.setattr("empiremuse.panel.state.asyncio.get_running_loop", no_loop)
    store = SessionStore(load_session_limits({}), clock=Clock())

    _configure_persistence(pool_with_db(), store, load_session_limits({}), SessionSecret("X", "s" * 64))

    assert not store.persistent and store.ready is True
    store.create_api(USER, GUILDS, FP)  # segue funcionando só em memória
