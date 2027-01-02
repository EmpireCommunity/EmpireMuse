"""ADR-0009: tokens de terceiros cifrados no banco (AES-256-GCM), nos caminhos de risco.

Chaves de teste fixas e sem uso real (bytes conhecidos). Banco falso para a migração; ``LocalDatabase`` real (TinyMongo em ``tmp_path``)
para provar que o que vai ao disco nunca é texto puro.
"""

from __future__ import annotations

import base64
import logging
import re
from copy import deepcopy
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from cachetools import TTLCache

from empiremuse.utils.data_cipher import (
    KEY_ENV,
    OLD_KEY_ENV,
    DataCipher,
    DataKeyMissing,
    DecryptFailed,
    InvalidDataKey,
    is_encrypted,
    key_id,
    parse_key,
)
from empiremuse.utils.data_migration import MIGRATION_BATCH, migrate, run_migration
from empiremuse.utils.data_secrets import StorePlan, boot_check
from empiremuse.utils.db import LocalDatabase, MongoDatabase
from empiremuse.utils.secret_fields import USERS_SCOPE, YOUTUBE_DOC_ID, SecretCodec, UnreadableSecret, field_aad
from empiremuse.utils.secret_store import LocalSecretStore, MongoSecretStore

pytestmark = pytest.mark.critical

KEY_A = bytes(range(32))
KEY_B = bytes(range(32, 64))
KEY_A_B64 = base64.b64encode(KEY_A).decode()
RPC_TOKEN = "R" * 40 + "pc0123456X"  # 50 caracteres como o do RPC
SESSION_KEY = "sessao-lastfm-de-teste-" + "x" * 9  # 32 caracteres como a do Last.fm
REFRESH = "1//refresh-token-de-teste"
EMAIL = "conta.teste@example.com"
USERS = ("global", "users")
PREFIX_LEN = len("enc:v1:12345678:")


def _user(token: str = RPC_TOKEN, sessionkey: str = SESSION_KEY) -> dict[str, Any]:
    return {"ver": 1.6, "token": token, "lastfm": {"username": "fulano", "sessionkey": sessionkey, "scrobble": True}}


def _seal_user(cipher: DataCipher, doc_id: str, doc: Optional[dict] = None) -> dict[str, Any]:
    return SecretCodec(cipher).seal_doc(doc or _user(), doc_id, *USERS)


def _codec(cipher: DataCipher, *, legacy: bool = True) -> SecretCodec:
    """``legacy``: o banco ainda não tem marca de migração nem cifrado (a subida decidiria ``trust_plaintext`` assim)."""
    codec = SecretCodec(cipher)
    codec.trust_plaintext = legacy
    return codec


def _plan(store, trust: Optional[bool] = True) -> list[StorePlan]:
    return [StorePlan(store, trust, True)]


def _local(tmp_path, cipher: DataCipher, *, legacy: bool = True) -> LocalDatabase:
    database = LocalDatabase(str(tmp_path / "db"))
    database.install_secret_codec(_codec(cipher, legacy=legacy))
    return database


def _raw(database: LocalDatabase, doc_id: str) -> dict:
    return database._connect["global"]["users"].find_one({"_id": doc_id})


def _assert_no_secret_in(text: str, *secrets: str) -> None:
    for secret in secrets:
        assert secret not in text


def _flip(text: str, index: int) -> str:
    return text[:index] + ("A" if text[index] != "A" else "B") + text[index + 1 :]


async def _no_sleep(_seconds: float) -> None:
    return None


class FakeStore:
    """O banco cru da migração (protocolo de ``utils/secret_store.py``): ``global.users`` e o ``youtube_data``."""

    def __init__(self, users: dict[str, dict], youtube: Optional[dict] = None, *, fail: bool = False) -> None:
        self.users = users
        self.youtube = youtube
        self.fail = fail
        self.pages: list[Optional[str]] = []
        self.before_replace = None  # gancho: simula uma gravação concorrente
        self.marker: Optional[dict] = None

    def _check(self) -> None:
        if self.fail:
            raise ConnectionError("sem banco")

    async def user_page(self, after_id, limit, *, skip_kid):
        self._check()
        self.pages.append(after_id)

        def pending(doc):
            values = [doc.get("token"), (doc.get("lastfm") or {}).get("sessionkey")]
            return any(v and (skip_kid is None or not v.startswith(f"enc:v1:{skip_kid}:")) for v in values)

        ids = sorted(i for i in self.users if (after_id is None or i > after_id) and pending(self.users[i]))
        return [deepcopy({"_id": i, **self.users[i]}) for i in ids][:limit]

    async def users_matching(self, pattern, limit):
        self._check()
        regex = re.compile(pattern)
        docs = [
            deepcopy({"_id": i, **d})
            for i, d in sorted(self.users.items())
            if any(
                isinstance(v, str) and regex.match(v)
                for v in (d.get("token"), (d.get("lastfm") or {}).get("sessionkey"))
            )
        ]
        return docs[:limit]

    async def youtube_doc(self):
        self._check()
        return deepcopy(self.youtube)

    async def replace_field_if_unchanged(self, scope, id_, field, old, new):
        if self.before_replace:
            self.before_replace(id_)
        target = self.youtube if scope[1] == "global" else self.users.get(id_)
        if target is None or target.get(field) != old:
            return False
        target[field] = deepcopy(new)
        return True

    async def count_matching(self, pattern):
        self._check()
        regex = re.compile(pattern)
        values = {"token": [d.get("token") for d in self.users.values()]}
        values["lastfm.sessionkey"] = [(d.get("lastfm") or {}).get("sessionkey") for d in self.users.values()]
        return {field: sum(1 for v in vs if isinstance(v, str) and regex.match(v)) for field, vs in values.items()}

    async def marker_doc(self):
        self._check()
        return deepcopy(self.marker)

    async def put_marker(self, fields):
        self._check()
        self.marker = {"_id": "data_secrets_migrated", **(self.marker or {}), **deepcopy(fields)}


def _stored_values(store: FakeStore) -> list[str]:
    values = [d.get("token") for d in store.users.values()]
    values += [d.get("lastfm", {}).get("sessionkey") for d in store.users.values()]
    values += list((store.youtube or {}).get("refresh_tokens", {}).values())
    return [v for v in values if v]


# --- cifra ---------------------------------------------------------------------------------------------------------------------------


def test_round_trip_format_and_random_nonce():
    cipher = DataCipher(KEY_A)
    aad = field_aad(*USERS, "1", ("token",))

    first, second = cipher.encrypt(RPC_TOKEN, aad), cipher.encrypt(RPC_TOKEN, aad)

    assert first.startswith(f"enc:v1:{key_id(KEY_A)}:") and RPC_TOKEN not in first
    assert first != second  # nonce novo a cada cifra
    assert cipher.decrypt(first, aad) == cipher.decrypt(second, aad) == RPC_TOKEN


@pytest.mark.parametrize(
    "mutate",
    [
        lambda v: _flip(v, len(v) - 2),  # o tag
        lambda v: _flip(v, PREFIX_LEN + 20),  # o corpo
        lambda v: v[:PREFIX_LEN] + "@@@",  # base64 inválido
        lambda v: "enc:v2:" + v[len("enc:v1:") :],  # versão desconhecida nunca vira texto puro
    ],
    ids=["tag", "corpo", "mal-formado", "versao"],
)
def test_tampering_is_detected_and_reads_as_absent(mutate, caplog):
    cipher = DataCipher(KEY_A)
    sealed = _seal_user(cipher, "1")
    sealed["token"] = mutate(sealed["token"])

    with caplog.at_level(logging.DEBUG):
        opened = SecretCodec(cipher).open_doc(sealed, "1", *USERS)

    assert opened["token"] == ""
    assert opened["lastfm"]["sessionkey"] == SESSION_KEY  # o outro campo segue legível
    assert "não decifrado" in caplog.text
    _assert_no_secret_in(caplog.text, RPC_TOKEN, sealed["token"], KEY_A_B64)


def test_wrong_key_reads_as_absent():
    sealed = _seal_user(DataCipher(KEY_A), "1")

    opened = SecretCodec(DataCipher(KEY_B)).open_doc(sealed, "1", *USERS)

    assert opened["token"] == "" and opened["lastfm"]["sessionkey"] == ""
    with pytest.raises(DecryptFailed) as error:
        DataCipher(KEY_B).decrypt(sealed["token"], field_aad(*USERS, "1", ("token",)))
    assert error.value.reason == "unknown_key"


def test_ciphertext_copied_to_another_user_or_field_does_not_decrypt():
    victim = _seal_user(DataCipher(KEY_A), "1")
    attacker = {**_user(token=victim["token"]), "lastfm": {"username": "x", "sessionkey": victim["token"]}}

    opened = SecretCodec(DataCipher(KEY_A)).open_doc(attacker, "2", *USERS)

    assert opened["token"] == "" and opened["lastfm"]["sessionkey"] == ""


def test_old_key_only_decrypts_and_new_writes_use_current_key():
    old_sealed = _seal_user(DataCipher(KEY_A), "1")
    rotating = DataCipher(KEY_B, KEY_A)

    opened = SecretCodec(rotating).open_doc(old_sealed, "1", *USERS)
    resealed = SecretCodec(rotating).seal_doc(opened, "1", *USERS)

    assert opened["token"] == RPC_TOKEN
    assert rotating.is_current(resealed["token"]) and not rotating.is_current(old_sealed["token"])
    assert SecretCodec(DataCipher(KEY_B)).open_doc(resealed, "1", *USERS)["token"] == RPC_TOKEN


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({KEY_ENV: "não-é-base64!"}, KEY_ENV),
        ({KEY_ENV: base64.b64encode(b"curta").decode()}, "32 bytes"),
        ({KEY_ENV: "", OLD_KEY_ENV: KEY_A_B64}, OLD_KEY_ENV),
    ],
    ids=["base64", "tamanho", "antiga-sem-atual"],
)
def test_invalid_key_config_is_refused_without_echoing_the_value(config, message):
    with pytest.raises(InvalidDataKey) as error:
        DataCipher.from_config(config)

    assert message in str(error.value)
    _assert_no_secret_in(str(error.value), *(value for value in config.values() if value))


def test_key_accepts_standard_and_urlsafe_base64_and_blank_means_absent():
    assert parse_key(KEY_ENV, KEY_A_B64) == KEY_A
    assert parse_key(KEY_ENV, base64.urlsafe_b64encode(KEY_A).decode()) == KEY_A
    assert parse_key(KEY_ENV, "  ") is None and parse_key(KEY_ENV, None) is None


# --- sem chave -----------------------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_without_key_tokens_read_as_absent_and_storing_one_is_refused(tmp_path, caplog):
    database = _local(tmp_path, DataCipher(None))
    database._connect["global"]["users"].insert_one({"_id": "1", **_user()})  # legado em texto puro

    found = await database.find_doc("1", db_name="users", collection="global")
    with caplog.at_level(logging.DEBUG), pytest.raises(DataKeyMissing):
        await database.update_data("2", _user(), db_name="users", collection="global")

    assert found["token"] == "" and found["lastfm"]["sessionkey"] == ""
    assert _raw(database, "2") is None  # nada gravado
    assert "EMPIREMUSE_DATA_KEY" in caplog.text
    _assert_no_secret_in(caplog.text, RPC_TOKEN, SESSION_KEY)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("users", "fail", "start"),
    [
        ({"1": {"token": "enc:v1:abcdef01:xxxx"}}, False, False),
        ({"1": _user()}, False, False),
        ({"1": _user(token="", sessionkey="")}, False, True),
        ({}, True, False),
    ],
    ids=["ha-cifrado-recusa", "legado-recusa", "instalacao-nova-sobe-com-erro", "banco-fora-recusa"],
)
async def test_boot_without_key_follows_the_rule(users, fail, start):
    decision = await boot_check(FakeStore(users, fail=fail), DataCipher(None))

    assert (decision.start, decision.status) == (start, "fail")  # sempre ERROR no log
    assert KEY_ENV in decision.detail


@pytest.mark.asyncio
async def test_boot_with_key_and_db_down_starts_with_a_warning():
    decision = await boot_check(FakeStore({}, fail=True), DataCipher(KEY_A))

    assert decision.start and decision.status == "warn"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("users", "youtube", "start"),
    [
        ({"1": _user(), "2": _seal_user(DataCipher(KEY_A), "2")}, None, True),
        ({"1": _seal_user(DataCipher(KEY_B), "1")}, None, False),  # chave desconhecida (a errada, ou faltou a _OLD)
        ({"1": {"token": "enc:v2:abc"}}, None, False),  # versão desconhecida
        ({"1": {**_user(), "token": _flip(_seal_user(DataCipher(KEY_A), "1")["token"], -2)}}, None, False),
        ({}, {"refresh_tokens": {EMAIL: "enc:v1:deadbeef:AAAA"}}, False),
    ],
    ids=["conferida", "kid-desconhecido", "versao-desconhecida", "amostra-adulterada", "youtube-kid-desconhecido"],
)
async def test_boot_with_key_refuses_values_it_cannot_read(users, youtube, start, caplog):
    store = FakeStore(users, youtube={"_id": YOUTUBE_DOC_ID, **youtube} if youtube else None)

    with caplog.at_level(logging.DEBUG):
        decision = await boot_check(store, DataCipher(KEY_A))

    assert decision.start is start and decision.status == ("ok" if start else "fail")
    _assert_no_secret_in(decision.detail + caplog.text, RPC_TOKEN, SESSION_KEY, EMAIL, *_stored_values(store))


@pytest.mark.asyncio
@pytest.mark.regression
async def test_unknown_key_then_unrelated_write_keeps_the_stored_ciphertext(tmp_path):
    """Regressão: com a chave errada o token lia "" e a gravação seguinte (``last_tracks``) o apagava para sempre."""
    database = _local(tmp_path, DataCipher(KEY_A))
    foreign = _seal_user(DataCipher(KEY_B), "1")
    database._connect["global"]["users"].insert_one({"_id": "1", **foreign})

    doc = await database.find_doc("1", db_name="users", collection="global")
    await database.update_data("1", {**doc, "last_tracks": ["x"]}, db_name="users", collection="global")

    assert doc["token"] == "" and not doc["lastfm"]["sessionkey"]
    raw = _raw(database, "1")
    assert raw["token"] == foreign["token"] and raw["lastfm"]["sessionkey"] == foreign["lastfm"]["sessionkey"]
    assert raw["last_tracks"] == ["x"]


@pytest.mark.asyncio
@pytest.mark.regression
async def test_no_key_with_legacy_tokens_then_unrelated_write_keeps_them(tmp_path):
    """Regressão: sem chave o legado lia "" e a gravação seguinte o apagava; agora a subida recusa e a gravação preserva."""
    database = _local(tmp_path, DataCipher(None))
    database._connect["global"]["users"].insert_one({"_id": "1", **_user()})

    decision = await boot_check(LocalSecretStore(database), DataCipher(None))
    doc = await database.find_doc("1", db_name="users", collection="global")
    await database.update_data("1", {**doc, "custom_prefix": "?"}, db_name="users", collection="global")

    assert decision.start is False
    assert doc["token"] == "" and isinstance(doc["token"], UnreadableSecret)
    raw = _raw(database, "1")
    assert (raw["token"], raw["lastfm"]["sessionkey"], raw["custom_prefix"]) == (RPC_TOKEN, SESSION_KEY, "?")


@pytest.mark.asyncio
async def test_an_explicit_empty_value_still_unlinks_an_unreadable_token(tmp_path):
    database = _local(tmp_path, DataCipher(KEY_A))
    database._connect["global"]["users"].insert_one({"_id": "1", **_seal_user(DataCipher(KEY_B), "1")})

    doc = deepcopy(await database.find_doc("1", db_name="users", collection="global"))  # o deepcopy do change_user_doc
    doc["lastfm"]["sessionkey"] = ""  # desligar o Last.fm
    await database.update_data("1", doc, db_name="users", collection="global")

    raw = _raw(database, "1")
    assert raw["lastfm"]["sessionkey"] == "" and is_encrypted(raw["token"])  # o RPC ilegível segue como estava


# --- banco real (TinyMongo) ----------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_database_never_writes_plaintext_and_reads_it_back(tmp_path):
    database = _local(tmp_path, DataCipher(KEY_A))
    doc = _user()

    await database.update_data("1", doc, db_name="users", collection="global")
    database.cache.clear()

    raw = _raw(database, "1")
    assert is_encrypted(raw["token"]) and is_encrypted(raw["lastfm"]["sessionkey"])
    _assert_no_secret_in(str(raw), RPC_TOKEN, SESSION_KEY)
    assert doc["token"] == RPC_TOKEN  # quem chamou segue com o texto puro
    read = await database.get_data("1", db_name="users", collection="global", default_model={"users": _user("", "")})
    found = await database.find_doc("1", db_name="users", collection="global")
    assert read["token"] == found["token"] == RPC_TOKEN
    assert found["lastfm"]["sessionkey"] == SESSION_KEY


@pytest.mark.asyncio
async def test_legacy_plaintext_is_read_and_reencrypted_on_next_write(tmp_path):
    database = _local(tmp_path, DataCipher(KEY_A))
    database._connect["global"]["users"].insert_one({"_id": "1", **_user()})

    doc = await database.find_doc("1", db_name="users", collection="global")
    await database.update_data("1", {**doc, "custom_prefix": "?"}, db_name="users", collection="global")

    assert doc["token"] == RPC_TOKEN
    raw = _raw(database, "1")
    assert is_encrypted(raw["token"]) and is_encrypted(raw["lastfm"]["sessionkey"])


@pytest.mark.asyncio
async def test_youtube_refresh_tokens_are_sealed_per_account(tmp_path, caplog):
    database = _local(tmp_path, DataCipher(KEY_A))
    table = database._connect["global"]["global"]

    await database.update_data(
        YOUTUBE_DOC_ID, {"refresh_tokens": {EMAIL: REFRESH}}, db_name="global", collection="global"
    )
    raw = table.find_one({"_id": YOUTUBE_DOC_ID})
    assert is_encrypted(raw["refresh_tokens"][EMAIL])
    assert (await database.find_doc(YOUTUBE_DOC_ID, db_name="global", collection="global"))["refresh_tokens"] == {
        EMAIL: REFRESH
    }
    table.update_one(
        {"_id": YOUTUBE_DOC_ID}, {"$set": {"refresh_tokens": {EMAIL: _flip(raw["refresh_tokens"][EMAIL], -3)}}}
    )
    with caplog.at_level(logging.DEBUG):
        tampered = await database.find_doc(YOUTUBE_DOC_ID, db_name="global", collection="global")

    assert tampered["refresh_tokens"][EMAIL] == ""
    _assert_no_secret_in(caplog.text, REFRESH, EMAIL)


@pytest.mark.asyncio
async def test_local_migration_primitives_round_trip(tmp_path):
    database = _local(tmp_path, DataCipher(KEY_A))
    table = database._connect["global"]["users"]
    table.insert_one({"_id": "1", **_user()})
    table.insert_one({"_id": "2", **_user(token="", sessionkey="")})

    report = await migrate(LocalSecretStore(database), DataCipher(KEY_A), trust_plaintext=True, sleep=_no_sleep)
    again = await migrate(LocalSecretStore(database), DataCipher(KEY_A), trust_plaintext=True, sleep=_no_sleep)

    assert (report.encrypted, report.batches) == (2, 1)
    assert again.batches == 0  # a página só traz o que não está na chave atual
    assert is_encrypted(_raw(database, "1")["token"]) and _raw(database, "1")["lastfm"]["username"] == "fulano"
    assert (await boot_check(LocalSecretStore(database), DataCipher(KEY_A))).status == "ok"
    assert await database.find_doc("1", db_name="users", collection="global") == {"_id": "1", **_user()}


@pytest.mark.asyncio
async def test_migration_never_resurrects_an_erased_document(tmp_path):
    database = _local(tmp_path, DataCipher(KEY_A))
    database._connect["global"]["users"].insert_one({"_id": "1", **_user()})
    store = LocalSecretStore(database)
    page = await store.user_page(None, 10, skip_kid=None)
    database._connect["global"]["users"].delete_one({"_id": "1"})  # o apagamento de dados roda no meio

    replaced = await store.replace_field_if_unchanged(USERS_SCOPE, "1", "token", page[0]["token"], "enc:v1:x")

    assert replaced is False and _raw(database, "1") is None


# --- migração (banco falso) ----------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_migration_encrypts_legacy_and_rotates_old_key_and_is_idempotent(caplog):
    store = FakeStore(
        {"1": _user(), "2": _seal_user(DataCipher(KEY_A), "2"), "3": _user(token="", sessionkey="")},
        youtube={"_id": YOUTUBE_DOC_ID, "refresh_tokens": {EMAIL: REFRESH}},
    )
    cipher = DataCipher(KEY_B, KEY_A)
    codec = _codec(cipher)

    with caplog.at_level(logging.DEBUG):
        await run_migration(_plan(store), codec)
        second = await migrate(store, cipher, trust_plaintext=True, sleep=_no_sleep)

    assert "3 cifrado(s), 2 recifrado(s)" in caplog.text
    assert codec.trust_plaintext is False  # terminou sem teto: texto puro deixa de valer
    assert (second.encrypted, second.rotated, second.changed) == (0, 0, 0)  # idempotente
    assert all(cipher.is_current(v) for v in _stored_values(store))  # nenhum texto puro sobrou
    assert SecretCodec(DataCipher(KEY_B)).open_doc(store.users["2"], "2", *USERS)["token"] == RPC_TOKEN
    _assert_no_secret_in(caplog.text, RPC_TOKEN, SESSION_KEY, REFRESH, EMAIL, KEY_A_B64, *_stored_values(store))


@pytest.mark.asyncio
async def test_plaintext_planted_after_the_migration_reads_as_absent_and_is_never_sealed(tmp_path, caplog):
    database = _local(tmp_path, DataCipher(KEY_A))
    database._connect["global"]["users"].insert_one({"_id": "1", **_user()})
    await run_migration(_plan(LocalSecretStore(database)), database.secret_codec)
    planted = "plantado-por-quem-escreve-no-banco"
    database._connect["global"]["users"].update_one({"_id": "1"}, {"$set": {"token": planted}})

    with caplog.at_level(logging.DEBUG):
        doc = await database.find_doc("1", db_name="users", collection="global")
    await database.update_data("1", doc, db_name="users", collection="global")

    assert doc["token"] == "" and doc["lastfm"]["sessionkey"] == SESSION_KEY
    assert _raw(database, "1")["token"] == planted  # nunca cifrado (nunca vira um token que o bot usa)
    assert "fora de um banco legado" in caplog.text
    _assert_no_secret_in(caplog.text, planted)


@pytest.mark.asyncio
async def test_a_capped_or_failed_migration_keeps_trusting_legacy_plaintext():
    capped = FakeStore({str(i): _user() for i in range(10, 10 + MIGRATION_BATCH * 2)})
    codec = _codec(DataCipher(KEY_A))

    await run_migration(_plan(capped), codec, max_batches=1, sleep=_no_sleep)
    await run_migration(_plan(FakeStore({}, fail=True)), codec)

    assert codec.trust_plaintext is True


@pytest.mark.asyncio
async def test_migration_is_bounded_and_pages_forward():
    store = FakeStore({str(i): _user() for i in range(10, 15)})
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    report = await migrate(store, DataCipher(KEY_A), batch_size=2, max_batches=2, trust_plaintext=True, sleep=sleep)

    assert report.capped and report.batches == 2 and report.encrypted == 8  # 2 lotes x 2 documentos x 2 campos
    assert store.pages == [None, "11"]  # nunca relê a mesma página
    assert len(sleeps) == 2
    assert store.users["14"]["token"] == RPC_TOKEN  # o resto fica para a próxima subida


@pytest.mark.asyncio
async def test_migration_skips_unreadable_values_and_concurrent_writes():
    foreign = _seal_user(DataCipher(KEY_B), "1")  # chave que não temos
    store = FakeStore({"1": deepcopy(foreign), "2": _user()})
    store.before_replace = lambda id_: store.users["2"].__setitem__("token", "novo-gravado-no-meio")

    report = await migrate(store, DataCipher(KEY_A), trust_plaintext=True, sleep=_no_sleep)

    assert report.unreadable == 2 and store.users["1"] == foreign  # nunca destrói o que não decifra
    assert store.users["2"]["token"] == "novo-gravado-no-meio"  # a gravação do meio vence
    assert report.changed == 1 and report.encrypted == 1  # o lastfm do 2 foi trocado; o token mudou no meio


@pytest.mark.asyncio
async def test_migration_without_key_does_nothing():
    store = FakeStore({"1": _user()})

    report = await migrate(store, DataCipher(None), trust_plaintext=True, sleep=_no_sleep)

    assert report.batches == 0 and store.users["1"]["token"] == RPC_TOKEN


# --- MongoDatabase (cliente falso; o mongod real fica em test_mongo_integracao.py) ------------------------------------------------------


class _FakeMongoUsers:
    def __init__(self) -> None:
        self.stored: dict[str, dict] = {}
        self.updates: list[tuple[dict, dict, dict]] = []

    async def update_one(self, flt, update, **kwargs):
        self.updates.append((flt, update, kwargs))
        doc = self.stored.get(flt["_id"])
        matches = doc is not None and all(doc.get(k) == v for k, v in flt.items() if k != "_id")
        if matches or (doc is None and kwargs.get("upsert")):
            self.stored[flt["_id"]] = {**(doc or {"_id": flt["_id"]}), **update["$set"]}
        return SimpleNamespace(modified_count=int(matches))

    async def find_one(self, flt, *args):
        return deepcopy(self.stored.get(flt["_id"]))


def _mongo(users: _FakeMongoUsers, cipher: DataCipher) -> MongoDatabase:
    database: Any = MongoDatabase.__new__(MongoDatabase)
    database.cache = TTLCache(maxsize=10, ttl=300)
    database._connect = {"global": {"users": users}}
    database.install_secret_codec(SecretCodec(cipher))
    return database


@pytest.mark.asyncio
async def test_mongo_update_seals_and_find_doc_opens():
    users = _FakeMongoUsers()
    database = _mongo(users, DataCipher(KEY_A))

    await database.update_data("1", _user(), db_name="users", collection="global")

    _flt, update, kwargs = users.updates[0]
    assert kwargs == {"upsert": True}
    assert is_encrypted(update["$set"]["token"]) and is_encrypted(update["$set"]["lastfm"]["sessionkey"])
    _assert_no_secret_in(str(update), RPC_TOKEN, SESSION_KEY)
    assert database.cache["global:users:1"]["token"] == RPC_TOKEN  # o cache guarda o texto puro, nunca o cifrado
    found = await database.find_doc("1", db_name="users", collection="global")
    assert found["token"] == RPC_TOKEN and found["lastfm"]["sessionkey"] == SESSION_KEY


@pytest.mark.asyncio
async def test_mongo_conditional_replace_never_upserts():
    users = _FakeMongoUsers()
    database = _mongo(users, DataCipher(KEY_A))

    replaced = await MongoSecretStore(database).replace_field_if_unchanged(
        USERS_SCOPE, "9", "token", RPC_TOKEN, "enc:v1:x"
    )

    flt, update, kwargs = users.updates[0]
    assert replaced is False and "9" not in users.stored
    assert flt == {"_id": "9", "token": RPC_TOKEN} and update == {"$set": {"token": "enc:v1:x"}} and kwargs == {}


# --- subida do pool ------------------------------------------------------------------------------------------------------------------


class _Boot:
    def __init__(self) -> None:
        self.steps: list[tuple[str, str, str]] = []

    def step(self, name: str, status: str, detail: str = "") -> None:
        self.steps.append((name, status, detail))


def _pool(tmp_path, config: dict, raw_users: tuple[dict, ...] = ()):
    import asyncio

    from empiremuse.utils.client import BotPool
    from empiremuse.utils.user_locks import UserLocks

    pool: Any = BotPool.__new__(BotPool)
    pool.config = {"MONGO": "", **config}
    pool.mongo_database = None
    pool.local_database = LocalDatabase(str(tmp_path / "db"))
    for doc in raw_users:
        pool.local_database._connect["global"]["users"].insert_one(doc)
    pool.user_locks = UserLocks()
    pool.loop = asyncio.new_event_loop()
    return pool


@pytest.mark.parametrize("configured", [True, False])
def test_pool_boot_seals_the_files_with_a_key_and_warns_once_without(tmp_path, monkeypatch, caplog, configured):
    """T-1258: as filas salvas e as sessões no disco."""
    monkeypatch.setenv("EMPIREMUSE_HOME", str(tmp_path / "runtime"))
    queue = tmp_path / "runtime" / "local_database" / "saved_queues_json" / "users" / "45.json"
    queue.parent.mkdir(parents=True)
    queue.write_bytes(b"{}")
    orphan = queue.with_name("45.json.abcd1234.tmp")
    orphan.write_bytes(b"{}")
    pool = _pool(tmp_path, {KEY_ENV: KEY_A_B64 if configured else ""})
    try:
        with caplog.at_level(logging.WARNING):
            assert pool._setup_data_secrets(_Boot())
        pool.loop.run_until_complete(pool.seal_task)
    finally:
        pool.loop.close()

    assert queue.read_bytes().startswith(b"enc:v1:" if configured else b"{}")
    warnings = [record for record in caplog.records if "texto puro no disco" in record.getMessage()]
    assert len(warnings) == (0 if configured else 1) and not orphan.exists()


@pytest.mark.parametrize(
    ("config", "raw_users", "starts"),
    [
        ({KEY_ENV: "curta"}, (), False),
        ({KEY_ENV: ""}, ({"_id": "1", **_seal_user(DataCipher(KEY_A), "1")},), False),
        ({KEY_ENV: ""}, ({"_id": "1", **_user()},), False),
        ({KEY_ENV: ""}, ({"_id": "1", **_user(token="", sessionkey="")},), True),
        ({KEY_ENV: KEY_A_B64}, ({"_id": "1", **_user()},), True),
    ],
    ids=[
        "chave-mal-formada",
        "sem-chave-com-cifrado",
        "sem-chave-com-legado",
        "sem-chave-instalacao-nova",
        "com-chave",
    ],
)
def test_pool_boot_installs_the_codec_and_follows_the_missing_key_rule(tmp_path, config, raw_users, starts):
    pool = _pool(tmp_path, config, raw_users)
    boot = _Boot()
    try:
        started = pool._setup_data_secrets(boot)
        if pool.data_secrets_task is not None:
            pool.loop.run_until_complete(pool.data_secrets_task)
    finally:
        pool.loop.close()

    assert started is starts
    assert boot.steps[-1][0] == "Chave dos dados" and (boot.steps[-1][1] == "ok") is bool(config[KEY_ENV] and starts)
    _assert_no_secret_in(str(boot.steps), *(v for v in config.values() if v))
    if config[KEY_ENV] == KEY_A_B64:
        assert pool.local_database.secret_codec is not None
        assert is_encrypted(_raw(pool.local_database, "1")["token"])  # a migração da subida rodou
