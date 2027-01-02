"""A16 — ``MongoDatabase`` contra um ``mongo:8`` real, local e descartável.

Só roda com ``MONGO_TEST_URI`` apontando para localhost; sem a variável é pulado. Nunca lê ``MONGO`` nem o ``.env``: o banco
``global`` de produção guarda refresh tokens. O mongod sobe e fica pronto antes do pytest (gate); aqui não há espera por tempo.
Tudo roda num banco com nome único, apagado no fim.
"""

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from empiremuse.utils import db
from empiremuse.utils.db import DBModel, MongoDatabase
from empiremuse.utils.music import session_store
from tests.support.mongo_local import uri_so_local
from tests.support.retention_world import RetentionPool, erases_only_the_due_server

pytestmark = pytest.mark.integration

URI = os.environ.get("MONGO_TEST_URI", "")

if not URI:
    pytest.skip("MONGO_TEST_URI ausente: sem mongod descartável", allow_module_level=True)

if not uri_so_local(URI):
    pytest.fail(
        "MONGO_TEST_URI precisa ser mongodb:// e todos os hosts locais (localhost, 127.0.0.1, ::1)", pytrace=False
    )


async def _ciclo():
    banco = MongoDatabase(URI, timeout=5)
    nome = f"litmus_{uuid.uuid4().hex}"
    versao = db.db_models[DBModel.guilds]["ver"]
    try:
        # sem documento: o padrão, sem inserir
        assert (await banco.get_data(1, db_name=DBModel.guilds, collection=nome))["ver"] == versao
        assert await banco.query_data(DBModel.guilds, nome) == []

        # push
        await banco.push_data({"_id": "2", "ver": versao, "autoplay": True}, db_name=DBModel.guilds, collection=nome)
        banco.cache.clear()
        assert (await banco.get_data(2, db_name=DBModel.guilds, collection=nome))["autoplay"] is True

        # migração por versão: salva de volta já na versão nova, preservando o valor gravado
        await banco.push_data({"_id": "3", "ver": 0.5, "djroles": ["4"]}, db_name=DBModel.guilds, collection=nome)
        migrado = await banco.get_data(3, db_name=DBModel.guilds, collection=nome)
        assert migrado["ver"] == versao and migrado["djroles"] == ["4"]
        banco.cache.clear()
        assert (await banco._connect[nome][DBModel.guilds].find_one({"_id": "3"}))["ver"] == versao

        # update com upsert (documento novo) e sobre o existente
        await banco.update_data(5, {"x": 1, "ver": versao}, db_name=DBModel.guilds, collection=nome)
        await banco.update_data(5, {"x": 2}, db_name=DBModel.guilds, collection=nome)
        assert (await banco._connect[nome][DBModel.guilds].find_one({"_id": "5"}))["x"] == 2

        # query com e sem limit, filtro e iter
        todos = await banco.query_data(DBModel.guilds, nome)
        assert sorted(d["_id"] for d in todos) == ["2", "3", "5"]
        assert len(await banco.query_data(DBModel.guilds, nome, limit=2)) == 2
        assert [d["_id"] for d in await banco.query_data(DBModel.guilds, nome, {"x": 2})] == ["5"]
        assert sorted([d["_id"] async for d in banco.iter_data(DBModel.guilds, nome)]) == ["2", "3", "5"]

        # delete invalida o cache
        banco.cache[f"{nome}:{DBModel.guilds}:2"] = {"velho": True}
        await banco.delete_data(2, DBModel.guilds, nome)
        assert f"{nome}:{DBModel.guilds}:2" not in banco.cache
        assert await banco._connect[nome][DBModel.guilds].find_one({"_id": "2"}) is None
    finally:
        await banco._connect.drop_database(nome)
        await banco._connect.close()


def test_mongo_database_round_trip_against_a_real_mongod():
    asyncio.run(_ciclo())


async def _ciclo_apagar_dados():
    """``delete_many`` e ``save_doc_cas`` (apagar meus dados, E1) contra o mongod real (o CI roda este arquivo com o serviço mongo, sem skip)."""
    banco = MongoDatabase(URI, timeout=5)
    nome = f"litmus_{uuid.uuid4().hex}"
    colecao = "radio_custom_favorites"
    try:
        for id_ in ("1:45", "2:45", "1:145"):
            await banco.update_data(id_, {"rev": 1}, db_name=colecao, collection=nome)
        banco.cache[f"{nome}:{colecao}:1:45"] = {"velho": True}

        apagados = await banco.delete_many(["1:45", "2:45", "9:45", "1:45"], db_name=colecao, collection=nome)

        assert apagados == 2  # o inexistente e o repetido não contam
        assert f"{nome}:{colecao}:1:45" not in banco.cache
        restantes = [d["_id"] async for d in banco.iter_data(db_name=colecao, collection=nome)]
        assert restantes == ["1:145"]
        assert await banco.delete_many([], db_name=colecao, collection=nome) == 0

        # iter_data com filtro (anonimização do updated_by): só os documentos do autor, sem varrer o resto
        for id_, autor in (("a", "45"), ("b", "145"), ("c", "45")):
            await banco.update_data(id_, {"rev": 1, "updated_by": autor}, db_name="radios", collection=nome)
        filtrados = [
            d["_id"] async for d in banco.iter_data(db_name="radios", collection=nome, filter={"updated_by": "45"})
        ]
        assert sorted(filtrados) == ["a", "c"]

        # compare-and-set: documento novo só se não existe; troca só se o rev bate
        assert await banco.save_doc_cas("r", {"rev": 1, "x": 1}, expected_rev=None, db_name=colecao, collection=nome)
        assert not await banco.save_doc_cas("r", {"rev": 9}, expected_rev=None, db_name=colecao, collection=nome)
        assert not await banco.save_doc_cas("r", {"rev": 3, "x": 2}, expected_rev=7, db_name=colecao, collection=nome)
        assert await banco.save_doc_cas("r", {"rev": 2, "x": 2}, expected_rev=1, db_name=colecao, collection=nome)
        guardado = await banco.find_doc("r", db_name=colecao, collection=nome)
        assert (guardado["rev"], guardado["x"]) == (2, 2)

        # delete_doc_cas: rev velho mantém o documento; o rev guardado apaga e tira do cache
        assert not await banco.delete_doc_cas("r", expected_rev=1, db_name=colecao, collection=nome)
        assert await banco.find_doc("r", db_name=colecao, collection=nome) is not None
        assert await banco.delete_doc_cas("r", expected_rev=2, db_name=colecao, collection=nome)
        assert await banco._connect[nome][colecao].find_one({"_id": "r"}) is None
        assert f"{nome}:{colecao}:r" not in banco.cache

        # documento legado sem ``rev`` (lido como 0): o rev 0 casa no save e no delete; outro rev não
        await banco._connect[nome][colecao].insert_one({"_id": "legado", "x": 1})
        await banco._connect[nome][colecao].insert_one({"_id": "legado2", "x": 1})
        assert not await banco.delete_doc_cas("legado", expected_rev=1, db_name=colecao, collection=nome)
        assert await banco.delete_doc_cas("legado", expected_rev=0, db_name=colecao, collection=nome)
        assert await banco._connect[nome][colecao].find_one({"_id": "legado"}) is None
        assert await banco.save_doc_cas("legado2", {"rev": 1, "x": 2}, expected_rev=0, db_name=colecao, collection=nome)
        assert (await banco._connect[nome][colecao].find_one({"_id": "legado2"}))["rev"] == 1
    finally:
        await banco._connect.drop_database(nome)
        await banco._connect.close()


def test_mongo_delete_many_and_save_doc_cas_against_a_real_mongod():
    asyncio.run(_ciclo_apagar_dados())


async def _ciclo_lista_de_banidos():
    """Lista de banidos (``banned_users``/``banned_guilds``): grava, relê sem cache, e o delete tira da lista."""
    banco = MongoDatabase(URI, timeout=5)
    nome = f"litmus_{uuid.uuid4().hex}"
    try:
        for modelo, id_ in ((DBModel.banned_users, 45), (DBModel.banned_guilds, 77)):
            await banco.update_data(id_, {"banned_at": 1, "reason": "teste"}, db_name=modelo, collection=nome)
            banco.cache.clear()
            lista = await banco.query_data(db_name=modelo, collection=nome)
            assert [(d["_id"], d["reason"]) for d in lista] == [(str(id_), "teste")]

            await banco.delete_data(id_, modelo, nome)
            assert await banco.query_data(db_name=modelo, collection=nome) == []
    finally:
        await banco._connect.drop_database(nome)
        await banco._connect.close()


def test_mongo_ban_list_round_trip_against_a_real_mongod():
    asyncio.run(_ciclo_lista_de_banidos())


async def _ciclo_registro_de_uso():
    """Registro de uso (``usage_events``): índices, insert em lote com TTL, patch e consulta por servidor, do mais novo ao mais velho."""
    banco = MongoDatabase(URI, timeout=5)
    nome = f"litmus_{uuid.uuid4().hex}"
    modelo = DBModel.usage_events
    try:
        await banco.ensure_event_indexes(db_name=modelo, collection=nome)
        await banco.ensure_event_indexes(db_name=modelo, collection=nome)  # idempotente
        indices = await banco._connect[nome][modelo].index_information()
        assert any(i.get("expireAfterSeconds") == 0 for i in indices.values())

        docs = [
            {"_id": "e1", "guild": 9, "ts": 100},
            {"_id": "e2", "guild": 9, "ts": 200},
            {"_id": "e3", "guild": 8, "ts": 300},
        ]
        await banco.append_events(docs, db_name=modelo, collection=nome, expire_after=timedelta(days=1))
        await banco.patch_event("e1", {"ok": True}, db_name=modelo, collection=nome)

        achados = await banco.find_events({"guild": 9, "ts": {"$gte": 0}}, db_name=modelo, collection=nome, limit=10)
        assert [d["_id"] for d in achados] == ["e2", "e1"]
        assert achados[1]["ok"] is True and "expire_at" in achados[0]
        assert len(await banco.find_events({}, db_name=modelo, collection=nome, limit=1)) == 1
    finally:
        await banco._connect.drop_database(nome)
        await banco._connect.close()


def test_mongo_usage_events_round_trip_against_a_real_mongod():
    asyncio.run(_ciclo_registro_de_uso())


async def _ciclo_indice_de_estacoes():
    """BK-4b: o índice único parcial (servidor, nome) recusa o nome repetido na inserção e na troca, deixa o legado sem ``name_norm`` de fora,
    não nasce sobre dados repetidos (só a contagem dos grupos) e o TTL é criado."""
    from empiremuse.utils.db import IndexDefinitionConflict, UniqueIndexViolation
    from empiremuse.utils.radio.stations import NAME_INDEX, NAME_INDEX_KEYS, NAME_INDEX_PARTIAL

    banco = MongoDatabase(URI, timeout=5)
    nome = f"litmus_{uuid.uuid4().hex}"
    colecao, repetida = "radio_stations", "radio_stations_dup"
    indice = {"partial": NAME_INDEX_PARTIAL, "name": NAME_INDEX, "collection": nome}
    try:
        await banco.ensure_unique_index(NAME_INDEX_KEYS, db_name=colecao, **indice)
        await banco.ensure_unique_index(NAME_INDEX_KEYS, db_name=colecao, **indice)  # idempotente
        with pytest.raises(IndexDefinitionConflict):  # o mesmo nome com outra definição (mexido à mão): 85/86, final
            await banco.ensure_unique_index(
                NAME_INDEX_KEYS,
                partial={"name_norm": {"$exists": True}},
                name=NAME_INDEX,
                db_name=colecao,
                collection=nome,
            )
        rock = {"guild_id": "1", "name_norm": "rock", "rev": 0}
        assert await banco.save_doc_cas("a", rock, expected_rev=None, db_name=colecao, collection=nome)
        assert not await banco.save_doc_cas(
            "a", rock, expected_rev=None, db_name=colecao, collection=nome
        )  # o _id: CAS
        with pytest.raises(UniqueIndexViolation):
            await banco.save_doc_cas("b", rock, expected_rev=None, db_name=colecao, collection=nome)
        assert await banco.save_doc_cas(
            "c", {**rock, "guild_id": "2"}, expected_rev=None, db_name=colecao, collection=nome
        )
        assert await banco.save_doc_cas(
            "d", {**rock, "name_norm": "jazz"}, expected_rev=None, db_name=colecao, collection=nome
        )
        with pytest.raises(UniqueIndexViolation):
            await banco.save_doc_cas("d", {**rock, "rev": 1}, expected_rev=0, db_name=colecao, collection=nome)
        await banco._connect[nome][colecao].insert_many([{"_id": "e", "guild_id": "1"}, {"_id": "f", "guild_id": "1"}])

        await banco._connect[nome][repetida].insert_many(
            [{"_id": str(i), "guild_id": "1", "name_norm": "rock"} for i in range(3)]
            + [{"_id": "x", "guild_id": "1", "name_norm": "pop"}]
        )
        with pytest.raises(UniqueIndexViolation):
            await banco.ensure_unique_index(NAME_INDEX_KEYS, db_name=repetida, **indice)
        grupos = await banco.count_duplicate_groups(
            [key for key, _ in NAME_INDEX_KEYS], match=NAME_INDEX_PARTIAL, db_name=repetida, collection=nome
        )
        assert grupos == 1

        await banco._connect[nome]["radio_ttl_mexido"].create_index("expire_at", expireAfterSeconds=60)
        with pytest.raises(IndexDefinitionConflict):  # TTL com outro prazo já existe
            await banco.ensure_ttl_index("expire_at", db_name="radio_ttl_mexido", collection=nome)
        await banco.ensure_ttl_index("expire_at", db_name="radio_resolved", collection=nome)
        info = await banco._connect[nome]["radio_resolved"].index_information()
        assert any(spec.get("expireAfterSeconds") == 0 and spec["key"] == [("expire_at", 1)] for spec in info.values())

        # a limpeza única das entradas antigas sem ``expire_at``: só elas saem
        await banco._connect[nome]["radio_resolved"].insert_many(
            [
                {"_id": "velha1", "at": 1.0},
                {"_id": "velha2", "at": 2.0},
                {"_id": "nova", "at": 3.0, "expire_at": datetime.now(timezone.utc) + timedelta(hours=1)},
            ]
        )
        apagadas = await banco.delete_matching(
            {"expire_at": {"$exists": False}}, db_name="radio_resolved", collection=nome
        )
        assert apagadas == 2
        assert [d["_id"] async for d in banco.iter_data("radio_resolved", nome)] == ["nova"]
    finally:
        await banco._connect.drop_database(nome)
        await banco._connect.close()


def test_mongo_station_name_index_and_resolved_ttl_against_a_real_mongod():
    asyncio.run(_ciclo_indice_de_estacoes())


async def _ciclo_playlists_de_cada_pessoa(monkeypatch):
    """S8: o índice do dono, os campos pedidos dentro de ``items``, o compare-and-set e o filtro pelo dono num MongoDB de verdade."""
    from types import SimpleNamespace

    from empiremuse.rules.user_playlists import Item, Limits
    from empiremuse.utils import user_playlists as store
    from empiremuse.utils.erasure import ErasureTombstones
    from empiremuse.utils.user_locks import UserLocks

    banco = MongoDatabase(URI, timeout=5)
    nome = f"litmus_{uuid.uuid4().hex}"
    monkeypatch.setattr(store, "GLOBAL_DB", nome)
    pool = SimpleNamespace(database=banco, user_locks=UserLocks(), erasure_tombstones=ErasureTombstones())
    playlists = store.UserPlaylists(pool, Limits(), wall_clock=lambda: 1_700_000_000.0)
    musica = Item(
        "a" * 16, "spotify", "Música", "Artista", 1000, "https://open.spotify.com/track/a", "https://i.scdn.co/a"
    )
    try:
        minha = await playlists.create(playlists.writer(1, lambda: True), "Minha", [musica])
        await playlists.create(playlists.writer(2, lambda: True), "De outra pessoa")
        assert "owner_1" in await banco._connect[nome][store.PLAYLISTS_DB].index_information()

        favoritas, resumo = await playlists.summaries(1)
        assert (favoritas.favorites, favoritas.rev) == (True, 0)  # vêm sempre, e nada delas está no banco
        assert (resumo.items[0].title, resumo.items[0].duration_ms, resumo.items[0].cover_url) == (
            "",
            1000,
            musica.cover_url,
        )
        assert await playlists.all(1) == [minha]
        with pytest.raises(store.PlaylistNotFound):
            await playlists.get(2, minha.id)
        with pytest.raises(store.PlaylistConflict):
            await playlists.delete(playlists.writer(1, lambda: True), minha.id, 7)
        await playlists.delete(playlists.writer(1, lambda: True), minha.id, 1)
        assert (await playlists.all(1), len(await playlists.all(2))) == ([], 1)
    finally:
        await banco._connect.drop_database(nome)
        await banco._connect.close()


def test_mongo_user_playlists_round_trip_against_a_real_mongod(monkeypatch):
    asyncio.run(_ciclo_playlists_de_cada_pessoa(monkeypatch))


async def _ciclo_contagem_das_mais_tocadas(monkeypatch):
    """S13: a soma num pedido só, o campo do TTL só na criação e os dois índices, num MongoDB de verdade. A música é de um dia que não
    vence: o monitor do TTL usa o relógio do mongod, e um documento já vencido poderia sumir no meio do teste."""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from empiremuse.rules.user_playlists import Item
    from empiremuse.utils import track_counts as store

    banco = MongoDatabase(URI, timeout=5)
    nome = f"litmus_{uuid.uuid4().hex}"
    monkeypatch.setattr(store, "GLOBAL_DB", nome)
    counts = store.TrackCounts(SimpleNamespace(database=banco), enabled=True, wall_clock=lambda: 1_700_000_000.0)
    musica = Item("a" * 32, "youtube", "Música", "Artista", 1000, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    try:
        await asyncio.gather(*(counts._save("2099-11-14", musica, 0) for _ in range(5)))
        table = banco._connect[nome][store.COUNTS_DB]
        [doc] = [each async for each in table.find()]
        indexes = await table.index_information()

        assert (doc["_id"], doc["n"], doc["title"]) == (f"2099-11-14:{musica.item_id}", 5, "Música")
        assert doc["expire_at"].replace(tzinfo=UTC) == datetime(2099, 12, 19, tzinfo=UTC)
        assert indexes["expire_at_1"]["expireAfterSeconds"] == 0 and "day_1" in indexes

        table_docs = [
            {"_id": f"2023-11-{day}:{key * 32}", "day": f"2023-11-{day}", "n": n}
            for day, key, n in [("06", "b", 99), ("07", "b", 7), ("13", "b", 8), ("14", "b", 99), ("13", "c", 14)]
        ]
        await table.insert_many(table_docs)
        window = {"first": "2023-11-07", "before": "2023-11-14", "at_least": 15}
        summed = await banco.sum_days(**window, db_name=store.COUNTS_DB, collection=nome)
        assert summed == [{"_id": "b" * 32, "n": 15, "newest": f"2023-11-13:{'b' * 32}"}]  # como no banco local

        await counts.hide(store.Hidden(musica.item_id, musica.url))
        assert [row.key for row in await counts.hidden()] == [musica.item_id]
        await counts._prune("2099-12-19")
        assert await table.count_documents({}) == 0
    finally:
        await banco._connect.drop_database(nome)
        await banco._connect.close()


def test_mongo_track_counts_add_up_and_expire_against_a_real_mongod(monkeypatch):
    asyncio.run(_ciclo_contagem_das_mais_tocadas(monkeypatch))


async def _ciclo_tokens_cifrados():
    """ADR-0009 contra o mongod real: a página da migração (``$type``/``$gt``/``$or`` e a chave atual em ``$not``/``$regex``), a troca
    condicional do subdocumento ``lastfm`` (ordem dos campos preservada), o regex da subida, a contagem por campo, a marca de migração
    e o documento do YouTube."""
    from empiremuse.utils.data_cipher import DataCipher, key_id
    from empiremuse.utils.data_migration import migrate, run_migration
    from empiremuse.utils.data_secrets import DONE, StorePlan, boot_check, plan_store, read_marker
    from empiremuse.utils.secret_fields import USERS_SCOPE, SecretCodec, field_aad
    from empiremuse.utils.secret_store import MongoSecretStore

    chave, outra = bytes(range(32)), bytes(range(32, 64))
    cifra = DataCipher(chave)
    banco = MongoDatabase(URI, timeout=5)
    nome = f"litmus_{uuid.uuid4().hex}"
    store = MongoSecretStore(banco, physical=nome)
    users = banco._connect[nome]["users"]

    async def noop(_s: float) -> None:
        return None

    def usuario(token: str, sessao: str) -> dict:
        return {"ver": 1.6, "token": token, "lastfm": {"username": "fulano", "sessionkey": sessao, "scrobble": True}}

    try:
        atual = SecretCodec(cifra).seal_doc(usuario("rpc-ja-cifrado", ""), "b", *USERS_SCOPE)
        await users.insert_many(
            [
                {"_id": "a", **usuario("rpc-legado", "sessao-legada")},
                {"_id": "b", **atual},
                {"_id": "c", **usuario("", "")},
                {"_id": "d", "ver": 1.6, "custom_prefix": "?"},
            ]
        )
        await banco._connect[nome]["global"].insert_one({"_id": "youtube_data", "refresh_tokens": {"x@y.com": "rt"}})

        assert [d["_id"] for d in await store.user_page(None, 10, skip_kid=None)] == ["a", "b"]
        assert [d["_id"] for d in await store.user_page(None, 10, skip_kid=key_id(chave))] == ["a"]
        assert [d["_id"] for d in await store.user_page("a", 10, skip_kid=None)] == ["b"]

        # troca condicional do subdocumento: o valor velho exato troca; um valor que mudou no meio não troca
        [cru] = await store.user_page(None, 1, skip_kid=None)
        assert not await store.replace_field_if_unchanged(
            USERS_SCOPE, "a", "lastfm", {**cru["lastfm"], "scrobble": False}, {}
        )

        assert (
            await plan_store(store, cifra, primary=True)
        ).trust is False  # sem marca, mas já há cifrado: não é legado
        codec = SecretCodec(cifra)
        await run_migration(
            [StorePlan(store, True, True)], codec, sleep=noop
        )  # o legado dele, como numa primeira subida
        assert read_marker(cifra, await store.marker_doc()) == (DONE, True) and codec.trust_plaintext is False
        assert (
            await plan_store(store, cifra, primary=True)
        ).trust is False  # a marca persiste: a próxima subida não confia
        relatorio = await migrate(store, cifra, trust_plaintext=False, sleep=noop)
        assert (relatorio.encrypted, relatorio.batches) == (0, 0)  # token e sessão do "a" e o refresh token
        guardado = await users.find_one({"_id": "a"})
        assert guardado["lastfm"]["username"] == "fulano" and guardado["lastfm"]["scrobble"] is True
        assert cifra.decrypt(
            guardado["lastfm"]["sessionkey"], field_aad(*USERS_SCOPE, "a", ("lastfm", "sessionkey"))
        ) == ("sessao-legada")
        assert (await boot_check(store, cifra)).start is True

        # chave desconhecida: o regex com lookahead da subida acha e recusa
        estranho = SecretCodec(DataCipher(outra)).seal_doc(usuario("rpc-outra-chave", ""), "e", *USERS_SCOPE)
        await users.insert_one({"_id": "e", **estranho})
        assert [d["_id"] for d in await store.users_matching(f"^enc:(?!v1:(?:{key_id(chave)}):)", 5)] == ["e"]
        assert await store.count_matching(f"^enc:(?!v1:(?:{key_id(chave)}):)") == {"token": 1, "lastfm.sessionkey": 0}
        assert (await boot_check(store, cifra)).start is False
        liberada = await boot_check(
            store, cifra, allow_unreadable=True
        )  # recuperação do operador: sobe, conta, não toca
        assert (liberada.start, liberada.status) == (
            True,
            "fail",
        ) and "token (chave desconhecida): 1" in liberada.detail
        assert (await users.find_one({"_id": "e"}))["token"] == estranho["token"]
        assert (await boot_check(store, DataCipher(None))).start is False  # sem chave e com tokens: não sobe
    finally:
        await banco._connect.drop_database(nome)
        await banco._connect.close()


def test_mongo_encrypted_tokens_migration_and_boot_against_a_real_mongod():
    asyncio.run(_ciclo_tokens_cifrados())


class _BancosProprios:
    """O cliente com um prefixo em cada banco: ``global`` e o de cada bot são só deste teste."""

    def __init__(self, cliente, prefixo):
        self._cliente, self._prefixo = cliente, prefixo

    def __getitem__(self, nome):
        return self._cliente[f"{self._prefixo}_{nome}"]


async def _ciclo_retencao_de_servidor():
    banco = MongoDatabase(URI, timeout=5)
    cliente, prefixo = banco._connect, f"litmus_{uuid.uuid4().hex[:12]}"
    banco._connect = _BancosProprios(cliente, prefixo)
    try:
        await erases_only_the_due_server(RetentionPool(banco, banco))
    finally:
        for nome in ("global", "900", session_store.NEW_COLLECTION):
            await cliente.drop_database(f"{prefixo}_{nome}")
        await cliente.close()


def test_mongo_guild_retention_against_a_real_mongod(monkeypatch, tmp_path):
    monkeypatch.setenv("EMPIREMUSE_HOME", str(tmp_path))
    asyncio.run(_ciclo_retencao_de_servidor())
