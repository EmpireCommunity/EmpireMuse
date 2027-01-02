# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import collections.abc
import json
import logging
import os
import shutil
from collections.abc import Iterable
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Optional, Union

import disnake
from cachetools import TTLCache
from disnake.ext import commands
from pymongo import AsyncMongoClient
from pymongo.errors import DuplicateKeyError, OperationFailure
from tinydb import where
from tinydb_serialization import Serializer, SerializationMiddleware
from tinymongo import TinyMongoClient
from tinymongo.serializers import DateTimeSerializer

from empiremuse import paths
from empiremuse.utils.atomic_storage import AtomicWriteStorage
from empiremuse.utils.secret_fields import SecretCodec

if TYPE_CHECKING:
    from empiremuse.utils.client import BotCore

logger = logging.getLogger(__name__)

# Só estes valores de MONGO_SSL_FIX (sem diferenciar maiúsculas) desligam a validação do certificado TLS (CWE-295).
MONGO_SSL_FIX_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})


def mongo_ssl_fix_enabled() -> bool:
    """Parse booleano estrito: ausente, vazio, ``false``, ``0`` ou qualquer outro valor mantém a validação ligada."""
    return os.environ.get("MONGO_SSL_FIX", "").lower() in MONGO_SSL_FIX_TRUE_VALUES


class DBModel:
    guilds = "guilds"
    users = "users"
    default = "default"
    usage_events = "usage_events"
    banned_guilds = "banned_guilds"
    banned_users = "banned_users"
    servers = "servers"


db_models = {
    DBModel.guilds: {
        "ver": 1.11,
        "player_controller": {
            "channel": None,
            "message_id": None,
            "skin": None,
            "static_skin": None,
            "skin_chosen": False,
            "static_skin_chosen": False,
            "fav_links": {},
        },
        "autoplay": False,
        "check_other_bots_in_vc": False,
        "queue_approval": False,
        "enable_restrict_mode": False,
        "default_player_volume": 100,
        "djroles": [],
    },
}

scrobble_model = {DBModel.users: {"ver": 1.0, "tracks": []}}

global_db_models = {
    DBModel.users: {
        "ver": 1.6,
        "fav_links": {},
        "integration_links": {},
        "token": "",
        "custom_prefix": "",
        "last_tracks": [],
        "lastfm": {
            "username": "",
            "sessionkey": "",
            "scrobble": False,
        },
    },
    DBModel.guilds: {
        "ver": 1.6,
        "prefix": "",
        "global_skin": False,
        "player_skin": None,
        "player_skin_static": None,
        "player_skin_chosen": False,  # 2.3: ``rules/skins.is_chosen``
        "player_skin_static_chosen": False,
        "voice_channel_status": "",
        "voice_status_permanent": None,  # None = nunca escolhido = ligado (2.1.2); um valor por servidor para todo o pool
        "radio_skin": None,  # None = nunca escolhido = ``rules/skins.DEFAULT_RADIO_LOOK`` (2.3, D5): a skin de todas as rádios
        "disc_motion": None,  # None = nunca escolhido = ligada (2.3): a animação do disco nas skins de imagem
        "custom_skins": {},
        "custom_skins_static": {},
        "listen_along_invites": {},
    },
    DBModel.default: {"ver": 1.0, "extra_tokens": {}},
}


async def get_prefix(bot: BotCore, message: disnake.Message):
    if str(message.content).startswith((f"<@!{bot.user.id}> ", f"<@{bot.user.id}> ")):
        return commands.when_mentioned(bot, message)

    try:
        user_prefix = bot.pool.user_prefix_cache[message.author.id]
    except KeyError:
        user_data = await bot.get_global_data(message.author.id, db_name=DBModel.users)
        bot.pool.user_prefix_cache[message.author.id] = user_data["custom_prefix"]
        user_prefix = user_data["custom_prefix"]

    if user_prefix and message.content.startswith(user_prefix):
        return user_prefix

    if not message.guild:
        return commands.when_mentioned_or(bot.default_prefix)

    try:
        guild_prefix = bot.pool.guild_prefix_cache[message.guild.id]
    except KeyError:
        data = await bot.get_global_data(message.guild.id, db_name=DBModel.guilds)
        guild_prefix = data.get("prefix")

    if not guild_prefix:
        guild_prefix = bot.config.get("DEFAULT_PREFIX") or "!!"

    return guild_prefix


def migration_saved_on_read(db_name: str) -> bool:
    """A migração de ``ver`` feita por ``get_data`` é regravada na própria leitura? Nunca no documento de um membro (``users``).

    O teste é só pelo nome da coleção: vale para toda coleção ``users``, em qualquer banco (hoje ``global.users`` e
    ``scrobbles.users``, as duas removidas pelo apagamento de dados), e não só para ``global.users``.

    Essa regravação não passa pelo lock do usuário nem pela conferência do apagamento de dados: se o apagamento rodasse entre
    a leitura e a escrita, o documento apagado voltaria ao banco. O documento do membro é devolvido já migrado, só em memória,
    e vai para o banco na próxima gravação dele (``change_user_doc`` e a conta do painel, que usam o lock do usuário).
    """
    return db_name != DBModel.users


LEGACY_REV = (
    0  # documento gravado antes do compare-and-set não tem ``rev``: as regras o leem como 0 (``rules/radio.py``)
)


def stored_rev(stored: collections.abc.Mapping) -> object:
    """O ``rev`` de um documento guardado; sem o campo vale ``LEGACY_REV``, como na leitura das regras."""
    return stored.get("rev", LEGACY_REV)


DAY_PREFIX, DAY_KEY_MAX = len("2026-12-21:"), 64  # o ``_id`` de ``add_one`` e ``sum_days`` é ``<dia>:<chave>``

DUPLICATE_KEY = 11000  # o código do MongoDB para chave repetida num índice único (na escrita e na criação do índice)


class UniqueIndexViolation(Exception):
    """A escrita (ou a criação de um índice único) bateu num índice único que NÃO é o ``_id``: quem chama traduz para o erro da regra."""


INDEX_DEFINITION_CODES = frozenset(
    {85, 86}
)  # IndexOptionsConflict, IndexKeySpecsConflict: o índice existe com outra definição


class IndexDefinitionConflict(Exception):
    """Já existe um índice com o mesmo nome (ou as mesmas chaves) e outra definição: só alguém mexendo no banco resolve, tentar de novo não."""


def rev_filter(expected_rev: int) -> dict:
    """O filtro do Mongo para "o ``rev`` guardado é ``expected_rev``": ``rev`` 0 também casa o documento antigo sem o campo."""
    if expected_rev == LEGACY_REV:
        return {"$or": [{"rev": LEGACY_REV}, {"rev": {"$exists": False}}]}
    return {"rev": expected_rev}


_ID_INDEX_MARK = "index: _id_ "  # como o MongoDB nomeia o índice do ``_id`` na mensagem do E11000
_INDEX_MARK = "index: "


def _is_id_key(error: DuplicateKeyError) -> bool:
    """A chave repetida é o ``_id`` (o documento já existe), e não um índice único secundário?

    Confere, na ordem, ``keyPattern``, ``keyValue`` e o nome do índice na mensagem (servidor antigo pode não mandar os dois primeiros).
    Sem nenhum desses sinais, conta como ``_id`` (o comportamento de antes).
    """
    details = error.details or {}
    for field in ("keyPattern", "keyValue"):
        keys = details.get(field)
        if isinstance(keys, dict) and keys:
            return set(keys) == {"_id"}
    message = str(details.get("errmsg") or error)
    if _ID_INDEX_MARK in message:
        return True
    return _INDEX_MARK not in message


class BaseDB:
    secret_codec: Optional[SecretCodec] = None  # ADR-0009: o pool sempre instala; sem codec (testes) nada é cifrado

    def __init__(self, cache_maxsize: int = 1000, cache_ttl=300):
        self.cache = TTLCache(maxsize=cache_maxsize, ttl=cache_ttl)

    def get_default(self, collection: str, db_name: Union[DBModel.guilds, DBModel.users]):
        if collection == "global":
            return deepcopy(global_db_models[db_name])
        return deepcopy(db_models[db_name])

    def install_secret_codec(self, codec: SecretCodec) -> None:
        self.secret_codec = codec

    def _codec(self, collection: str, db_name: str) -> Optional[SecretCodec]:
        codec = self.secret_codec
        return codec if codec is not None and codec.applies(collection, db_name) else None

    def _open_secrets(self, doc, id_, *, collection: str, db_name: str):
        """O documento lido com os tokens em texto puro (cópia); sem codec para esta coleção, o próprio ``doc``."""
        codec = self._codec(collection, db_name)
        return doc if codec is None or not isinstance(doc, dict) else codec.open_doc(doc, str(id_), collection, db_name)

    def _seal_secrets(self, doc: dict, id_, *, collection: str, db_name: str) -> dict:
        """A cópia que vai ao banco, com os tokens cifrados (``DataKeyMissing`` sem chave); quem chamou e o cache ficam com o texto puro."""
        codec = self._codec(collection, db_name)
        return doc if codec is None else codec.seal_doc(doc, str(id_), collection, db_name)


class DatetimeSerializer(Serializer):
    OBJ_CLASS = datetime

    def __init__(self, format="%Y-%m-%dT%H:%M:%S", *args, **kwargs):
        super(DatetimeSerializer, self).__init__(*args, **kwargs)
        self._format = format

    def encode(self, obj):
        return obj.strftime(self._format)

    def decode(self, s):
        return datetime.strptime(s, self._format)


class CustomTinyMongoClient(TinyMongoClient):
    @property
    def _storage(self):
        serialization = SerializationMiddleware(AtomicWriteStorage)
        serialization.register_serializer(DateTimeSerializer(), "TinyDate")
        return serialization


def _find_args(filter: Optional[dict], projection: Optional[dict]) -> tuple:
    """Os argumentos do ``find``: a projeção só vai quando foi pedida (quem não pede chama como sempre)."""
    return (filter or {},) if projection is None else (filter or {}, projection)


class LocalDatabase(BaseDB):
    def __init__(self, dir_=None, cache_maxsize=1000, cache_ttl=300):
        super().__init__(cache_maxsize=cache_maxsize, cache_ttl=cache_ttl)

        if dir_ is None or dir_ == "./local_database":
            dir_ = str(paths.RUNTIME_DIR / "local_database")

        self.dir = dir_

        if not os.path.isdir(dir_):
            os.makedirs(dir_)

        self._connect = CustomTinyMongoClient(dir_)

    async def get_data(
        self, id_: int, *, db_name: Union[DBModel.guilds, DBModel.users], collection: str, default_model: dict = None
    ):
        if not default_model:
            default_model = db_models

        id_ = str(id_)

        if (cached_result := self.cache.get(f"{collection}:{db_name}:{id_}")) is not None:
            return cached_result

        data = self._connect[collection][db_name].find_one({"_id": id_})

        if not data:
            data = deepcopy(default_model[db_name])
            data["_id"] = str(id_)
            self._connect[collection][db_name].insert_one(data)
            return data

        data = self._open_secrets(
            data, id_, collection=collection, db_name=db_name
        )  # antes do upgrade: o cache nunca vê cifrado
        if data["ver"] != default_model[db_name]["ver"]:
            data = update_values(deepcopy(default_model[db_name]), data)
            data["ver"] = default_model[db_name]["ver"]

            if migration_saved_on_read(db_name):
                await self.update_data(id_, data, db_name=db_name, collection=collection)

        return data

    async def update_data(
        self,
        id_,
        data: dict,
        *,
        db_name: Union[DBModel.guilds, DBModel.users],
        collection: str,
        default_model: dict = None,
        cached: bool = True,
    ):
        """Grava (upsert). ``cached=False`` para coleções que nunca são lidas pelo ``get_data``: não ocupa o cache dos servidores."""
        id_ = str(id_)
        data["_id"] = id_
        stored = self._seal_secrets(data, id_, collection=collection, db_name=db_name)

        # upsert como no MongoDatabase: documento novo também vai para o disco. Se a gravação falhar, o erro original
        # sobe e o cache não é atualizado (senão o dado "salvo" some quando o cache expirar).
        if not self._connect[collection][db_name].update_one({"_id": id_}, {"$set": stored}, upsert=True).raw_result:
            self._connect[collection][db_name].insert_one(stored)

        if cached:
            self.cache[f"{collection}:{db_name}:{id_}"] = data
        else:
            self.cache.pop(f"{collection}:{db_name}:{id_}", None)

        return data

    async def query_data(
        self,
        db_name: str,
        collection: str,
        filter: dict = None,
        limit: Optional[int] = None,
        projection: Optional[dict] = None,
    ):
        """Os documentos que casam com ``filter``; ``limit`` (se informado) é o máximo devolvido. Sem ``limit`` vem tudo.
        ``projection`` (se informada) escolhe os campos devolvidos."""
        cursor = self._connect[collection][db_name].find(*_find_args(filter, projection))
        cursor = cursor if limit is None else cursor.limit(limit)
        if self._codec(collection, db_name) is None:
            return cursor
        return [self._open_secrets(doc, doc.get("_id"), collection=collection, db_name=db_name) for doc in cursor]

    async def iter_data(self, db_name: str, collection: str, filter: dict = None):
        """Os documentos, um por vez. O TinyMongo já guarda a coleção na memória; a fotografia da lista evita que quem grava
        enquanto percorre mexa no que está sendo percorrido."""
        for document in list(self._connect[collection][db_name].find(filter or {})):
            yield self._open_secrets(document, document.get("_id"), collection=collection, db_name=db_name)

    # Coleção de eventos (registro de uso): sem o cache de documentos, em lote e fora do laço de eventos. O TinyMongo regrava o
    # arquivo inteiro a cada escrita e guarda todas as tabelas de um banco no mesmo arquivo; por isso os eventos ficam em um arquivo
    # só deles (``<banco>_events``), a escrita é em lote e roda em uma thread. Quem chama serializa o acesso.
    def _events(self, db_name: str, collection: str):
        return self._connect[f"{collection}_events"][db_name]

    async def append_events(self, docs: list[dict], *, db_name: str, collection: str, expire_after: timedelta) -> None:
        await asyncio.to_thread(self._events(db_name, collection).insert_many, docs)

    async def patch_event(self, id_: str, fields: dict, *, db_name: str, collection: str) -> None:
        await asyncio.to_thread(self._events(db_name, collection).update_one, {"_id": id_}, {"$set": fields})

    async def find_events(self, filter: dict, *, db_name: str, collection: str, limit: int) -> list[dict]:
        def read() -> list[dict]:
            rows = list(self._events(db_name, collection).find(filter))
            rows.sort(key=lambda doc: doc.get("ts", 0), reverse=True)
            return rows[:limit]

        return await asyncio.to_thread(read)

    async def purge_events(self, older_than_ms: int, *, db_name: str, collection: str) -> None:
        """Poda os eventos mais antigos que o corte (no MongoDB quem poda é o índice TTL)."""
        await asyncio.to_thread(self._events(db_name, collection).delete_many, {"ts": {"$lt": older_than_ms}})

    async def ensure_event_indexes(self, *, db_name: str, collection: str) -> None:
        return None

    async def ensure_unique_index(
        self, keys: list[tuple[str, int]], *, partial: dict, name: str, db_name: str, collection: str
    ) -> None:
        """Sem índice no TinyDB: a unicidade fica só com a trava em memória de quem grava (um processo)."""
        return None

    async def count_duplicate_groups(self, keys: list[str], *, match: dict, db_name: str, collection: str) -> int:
        return 0

    async def ensure_index(self, field: str, *, db_name: str, collection: str) -> None:
        """Sem índice no TinyDB: a coleção já está na memória."""
        return None

    async def ensure_ttl_index(self, field: str, *, db_name: str, collection: str) -> None:
        """Sem TTL no TinyDB: a validade fica com a conferência no código de quem lê."""
        return None

    async def add_one(self, id_, doc: dict, *, expire_at: datetime, db_name: str, collection: str) -> None:
        """Soma 1 a ``n`` do documento, criado com ``doc`` se não existe. Sem TTL no TinyDB: quem usa poda pelo dia."""
        table = self._connect[collection][db_name]
        if stored := table.find_one({"_id": str(id_)}):
            table.update_one({"_id": str(id_)}, {"$set": {"n": stored["n"] + 1}})
        else:
            table.insert_one({**doc, "_id": str(id_), "n": 1})

    async def sum_days(self, *, first: str, before: str, at_least: int, db_name: str, collection: str) -> list[dict]:
        """A soma de ``n`` por chave nos documentos ``<dia>:<chave>`` de ``first`` até antes de ``before``, só de quem chega a ``at_least``:
        ``{"_id": chave, "n": soma, "newest": _id do dia mais novo}``."""
        days = {"day": {"$gte": first, "$lt": before}}
        rows: dict[str, dict] = {}
        for doc in self._connect[collection][db_name].find(days, {"n": 1}):
            key, n = str(doc["_id"])[DAY_PREFIX:], doc.get("n")
            row = rows.setdefault(key, {"_id": key, "n": 0, "newest": ""})
            row["n"] += n if isinstance(n, int) and not isinstance(n, bool) else 0
            row["newest"] = max(row["newest"], str(doc["_id"]))
        return [row for row in rows.values() if row["n"] >= at_least]

    async def delete_matching(self, filter: dict, *, db_name: str, collection: str) -> int:
        """Sem TTL no TinyDB não há o que limpar por filtro (a validade é conferida por quem lê): nada é apagado."""
        return 0

    async def find_doc(self, id_, *, db_name: str, collection: str) -> Optional[dict]:
        """O documento como está no banco: sem cache e sem criar o padrão (``None`` se não existe)."""
        doc = self._connect[collection][db_name].find_one({"_id": str(id_)})
        return self._open_secrets(deepcopy(doc), id_, collection=collection, db_name=db_name) if doc else None

    async def save_doc_cas(self, id_, doc: dict, *, expected_rev: Optional[int], db_name: str, collection: str) -> bool:
        """Grava ``doc`` só se o ``rev`` guardado ainda é ``expected_rev`` (``None`` = o documento ainda não existe)."""
        id_ = str(id_)
        doc = self._seal_secrets(doc, id_, collection=collection, db_name=db_name)
        table = self._connect[collection][db_name]
        stored = table.find_one({"_id": id_})
        if expected_rev is None:
            if stored:
                return False
            table.insert_one({**doc, "_id": id_})
            return True
        if not stored or stored_rev(stored) != expected_rev:
            return False
        table.update_one({"_id": id_}, {"$set": {k: v for k, v in doc.items() if k != "_id"}})
        return True

    async def collection_names(self, database: str) -> list[str]:
        """Os nomes das coleções de ``database``."""
        return list(self._connect[database].list_collection_names())

    async def wipe(self, databases: Iterable[str], keep: frozenset[tuple[str, str]]) -> dict[str, int]:
        """Apaga toda tabela dos bancos ``databases`` (e dos ``<banco>_events`` dos eventos), menos as de ``keep`` = ``(banco, tabela)``.

        Devolve ``{"banco.tabela": documentos apagados}``. Só mexe nos bancos pedidos; o cache de documentos é esvaziado.
        """
        dropped: dict[str, int] = {}
        for name in databases:
            for db_label in (name, f"{name}_events"):
                database = self._connect[db_label]
                for table in list(database.list_collection_names()):
                    if (db_label, table) in keep:
                        continue
                    dropped[f"{db_label}.{table}"] = len(list(database[table].find({})))
                    database.drop_collection(table)
        self.cache.clear()
        return dropped

    async def delete_doc_cas(self, id_, *, expected_rev: int, db_name: str, collection: str) -> bool:
        """Apaga o documento só se o ``rev`` guardado ainda é ``expected_rev``."""
        id_ = str(id_)
        table = self._connect[collection][db_name]
        stored = table.find_one({"_id": id_})
        if not stored or stored_rev(stored) != expected_rev:
            return False
        table.delete_one({"_id": id_})
        self.cache.pop(f"{collection}:{db_name}:{id_}", None)
        return True

    async def delete_data(self, id_, db_name: str, collection: str):
        try:
            self._connect[collection][db_name].delete_one({"_id": str(id_)})
        except TypeError:
            return

        try:
            self.cache.pop(f"{collection}:{db_name}:{id_}")
        except KeyError:
            pass

    async def delete_many(self, ids: Iterable[str], *, db_name: str, collection: str) -> int:
        """Apaga os documentos de ``ids`` (id ausente não é erro) e esvazia as chaves do cache; devolve quantos existiam.
        Uma gravação só do arquivo, qualquer que seja a quantidade."""
        wanted = frozenset(str(i) for i in ids)
        table = self._connect[collection][db_name]
        if table.table is None:
            table.build_table()
        deleted = 0
        if wanted and (found := table.table.search(where("_id").test(wanted.__contains__))):
            table.table.remove(where("_id").test(wanted.__contains__))
            deleted = len(found)
        for id_ in wanted:
            self.cache.pop(f"{collection}:{db_name}:{id_}", None)
        return deleted


class MongoDatabase(BaseDB):
    def __init__(self, token: str, timeout=30, cache_maxsize=1000, cache_ttl=300):
        super().__init__(cache_maxsize=cache_maxsize, cache_ttl=cache_ttl)

        tls_options = {}

        if mongo_ssl_fix_enabled():
            # Sem a URI na mensagem: ela carrega a senha.
            logger.warning(
                "MONGO_SSL_FIX ativo: a validação do certificado TLS do MongoDB está DESLIGADA (só para depuração)."
            )
            tls_options = {"tls": True, "tlsAllowInvalidCertificates": True}

        # prazo de cada leitura e escrita no soquete (a escolha do servidor já tem o seu, de 30 s): sem ele uma escrita pendurada segura
        # as seguintes até o reinício. Não é o ``timeoutMS``, que limitaria também a vida inteira de um cursor longo.
        self._connect = AsyncMongoClient(
            token.strip("<>"), connectTimeoutMS=timeout * 1000, socketTimeoutMS=timeout * 1000, **tls_options
        )

    async def push_data(self, data, *, db_name: Union[DBModel.guilds, DBModel.users], collection: str):
        await self._connect[collection][db_name].insert_one(
            self._seal_secrets(data, data.get("_id"), collection=collection, db_name=db_name)
        )

    def panel_sessions_collection(self):
        """A coleção crua ``global.panel_sessions`` (T-PZ-SESS): sem cache, sem upsert e sem modelo padrão. Só o adaptador de
        ``panel/session_persistence.py`` a usa, nunca por ``get_data``/``update_data``."""
        return self._connect["global"]["panel_sessions"]

    async def update_from_json(self):
        dbs_dir = paths.RUNTIME_DIR / "local_dbs"
        backups_dir = dbs_dir / "backups"
        if not backups_dir.is_dir():
            backups_dir.mkdir(parents=True, exist_ok=True)

        if dbs_dir.is_dir():
            for f in os.listdir(dbs_dir):
                if not f.endswith(".json"):
                    continue

                with open(dbs_dir / f) as file:
                    data = json.load(file)

                for db_name, db_data in data.items():
                    if not db_data:
                        continue

                    for id_, d in db_data.items():
                        await self.update_data(id_=id_, data=d, db_name=db_name, collection=f[:-5])

                try:
                    shutil.move(str(dbs_dir / f), str(backups_dir / f))
                except Exception:
                    logger.exception("Falha em update_from_json")

    async def get_data(
        self, id_: int, *, db_name: Union[DBModel.guilds, DBModel.users], collection: str, default_model: dict = None
    ):
        if not default_model:
            default_model = db_models

        id_ = str(id_)

        if (cached_result := self.cache.get(f"{collection}:{db_name}:{id_}")) is not None:
            return cached_result

        data = await self._connect[collection][db_name].find_one({"_id": id_})

        if not data:
            return deepcopy(default_model[db_name])

        data = self._open_secrets(
            data, id_, collection=collection, db_name=db_name
        )  # antes do upgrade: o cache nunca vê cifrado
        if data["ver"] != default_model[db_name]["ver"]:
            data = update_values(deepcopy(default_model[db_name]), data)
            data["ver"] = default_model[db_name]["ver"]
            if migration_saved_on_read(db_name):
                await self.update_data(id_, data, db_name=db_name, collection=collection)

        return data

    async def update_data(
        self,
        id_,
        data: dict,
        *,
        db_name: Union[DBModel.guilds, DBModel.users, str],
        collection: str,
        default_model: dict = None,
        cached: bool = True,
    ):
        """Grava (upsert). ``cached=False`` para coleções que nunca são lidas pelo ``get_data``: não ocupa o cache dos servidores."""
        try:
            del data["_id"]
        except KeyError:
            pass

        stored = self._seal_secrets(data, id_, collection=collection, db_name=db_name)
        await self._connect[collection][db_name].update_one({"_id": str(id_)}, {"$set": stored}, upsert=True)
        if cached:  # só depois de gravar: gravação que falha não deixa dado "salvo" no cache
            self.cache[f"{collection}:{db_name}:{id_}"] = data
        else:
            self.cache.pop(f"{collection}:{db_name}:{id_}", None)
        return data

    async def query_data(
        self,
        db_name: str,
        collection: str,
        filter: dict = None,
        limit: Optional[int] = None,
        projection: Optional[dict] = None,
    ) -> list:
        """Os documentos que casam com ``filter`` numa lista; ``limit`` (se informado) é o máximo puxado do cursor.
        ``projection`` (se informada) escolhe os campos devolvidos."""
        cursor = self._connect[collection][db_name].find(*_find_args(filter, projection))
        if limit is not None:
            cursor = cursor.limit(limit)
        return [self._open_secrets(d, d.get("_id"), collection=collection, db_name=db_name) async for d in cursor]

    async def iter_data(self, db_name: str, collection: str, filter: dict = None):
        """O cursor do PyMongo Async entregue um documento por vez: nada da coleção é guardado na memória."""
        async for document in self._connect[collection][db_name].find(filter or {}):
            yield self._open_secrets(document, document.get("_id"), collection=collection, db_name=db_name)

    # Coleção de eventos (registro de uso): sem o cache de documentos. A retenção é do índice TTL em ``expire_at``.
    async def append_events(self, docs: list[dict], *, db_name: str, collection: str, expire_after: timedelta) -> None:
        expire_at = datetime.now(timezone.utc) + expire_after
        await self._connect[collection][db_name].insert_many(
            [{**doc, "expire_at": expire_at} for doc in docs], ordered=False
        )

    async def patch_event(self, id_: str, fields: dict, *, db_name: str, collection: str) -> None:
        await self._connect[collection][db_name].update_one({"_id": id_}, {"$set": fields})

    async def find_events(self, filter: dict, *, db_name: str, collection: str, limit: int) -> list[dict]:
        cursor = self._connect[collection][db_name].find(filter).sort("ts", -1).limit(limit)
        return [d async for d in cursor]

    async def purge_events(self, older_than_ms: int, *, db_name: str, collection: str) -> None:
        return None

    async def ensure_event_indexes(self, *, db_name: str, collection: str) -> None:
        events = self._connect[collection][db_name]
        await events.create_index("expire_at", expireAfterSeconds=0)
        await events.create_index([("guild", 1), ("ts", -1)])

    async def ensure_unique_index(
        self, keys: list[tuple[str, int]], *, partial: dict, name: str, db_name: str, collection: str
    ) -> None:
        """Cria (idempotente) o índice único PARCIAL ``keys``. Dados já repetidos impedem a criação: ``UniqueIndexViolation``."""
        try:
            await self._connect[collection][db_name].create_index(
                keys, unique=True, partialFilterExpression=partial, name=name
            )
        except OperationFailure as error:
            if error.code == DUPLICATE_KEY:
                raise UniqueIndexViolation from error
            if error.code in INDEX_DEFINITION_CODES:
                raise IndexDefinitionConflict from error
            raise

    async def count_duplicate_groups(self, keys: list[str], *, match: dict, db_name: str, collection: str) -> int:
        """Quantos grupos de ``keys`` têm mais de um documento entre os que casam ``match`` (só a contagem: nunca os valores)."""
        pipeline = [
            {"$match": match},
            {"$group": {"_id": {key: f"${key}" for key in keys}, "n": {"$sum": 1}}},
            {"$match": {"n": {"$gt": 1}}},
            {"$count": "groups"},
        ]
        cursor = await self._connect[collection][db_name].aggregate(pipeline)
        rows = [row async for row in cursor]
        return int(rows[0]["groups"]) if rows else 0

    async def ensure_index(self, field: str, *, db_name: str, collection: str) -> None:
        """Cria (idempotente) o índice simples de ``field``."""
        await self._connect[collection][db_name].create_index(field)

    async def ensure_ttl_index(self, field: str, *, db_name: str, collection: str) -> None:
        """O MongoDB apaga o documento quando a data em ``field`` passa (``expireAfterSeconds=0``); documento sem o campo não expira por aqui."""
        try:
            await self._connect[collection][db_name].create_index(field, expireAfterSeconds=0)
        except OperationFailure as error:
            if error.code in INDEX_DEFINITION_CODES:
                raise IndexDefinitionConflict from error
            raise

    async def add_one(self, id_, doc: dict, *, expire_at: datetime, db_name: str, collection: str) -> None:
        """Soma 1 a ``n`` do documento, criado com ``doc`` se não existe; ``expire_at`` é o campo do índice TTL."""
        await self._connect[collection][db_name].update_one(
            {"_id": str(id_)}, {"$inc": {"n": 1}, "$setOnInsert": {**doc, "expire_at": expire_at}}, upsert=True
        )

    async def sum_days(self, *, first: str, before: str, at_least: int, db_name: str, collection: str) -> list[dict]:
        """A soma de ``n`` por chave nos documentos ``<dia>:<chave>`` de ``first`` até antes de ``before``, só de quem chega a ``at_least``:
        ``{"_id": chave, "n": soma, "newest": _id do dia mais novo}``. A conta é do banco: só essas linhas vêm."""
        key = {"$substrBytes": ["$_id", DAY_PREFIX, DAY_KEY_MAX]}
        pipeline: list[dict] = [
            {"$match": {"day": {"$gte": first, "$lt": before}}},
            {"$project": {"n": 1}},
            {"$group": {"_id": key, "n": {"$sum": "$n"}, "newest": {"$max": "$_id"}}},
            {"$match": {"n": {"$gte": at_least}}},
        ]
        cursor = await self._connect[collection][db_name].aggregate(pipeline)
        return [row async for row in cursor]

    async def delete_matching(self, filter: dict, *, db_name: str, collection: str) -> int:
        """Apaga os documentos que casam ``filter`` e devolve quantos. Só para coleção sem cache de documento (o cache por id não é tocado)."""
        result = await self._connect[collection][db_name].delete_many(filter)
        return int(result.deleted_count)

    async def find_doc(self, id_, *, db_name: str, collection: str) -> Optional[dict]:
        """O documento como está no banco (com os tokens decifrados): sem cache e sem criar o padrão (``None`` se não existe)."""
        doc = await self._connect[collection][db_name].find_one({"_id": str(id_)})
        return self._open_secrets(doc, id_, collection=collection, db_name=db_name)

    async def save_doc_cas(self, id_, doc: dict, *, expected_rev: Optional[int], db_name: str, collection: str) -> bool:
        """Grava ``doc`` só se o ``rev`` guardado ainda é ``expected_rev`` (``None`` = o documento ainda não existe).

        Bater num índice único que não é o ``_id`` (nome de estação repetido no servidor) levanta ``UniqueIndexViolation``, nunca ``False``."""
        id_ = str(id_)
        table = self._connect[collection][db_name]
        body = {
            k: v for k, v in self._seal_secrets(doc, id_, collection=collection, db_name=db_name).items() if k != "_id"
        }
        if expected_rev is None:
            try:
                await table.insert_one({**body, "_id": id_})
            except DuplicateKeyError as error:
                if _is_id_key(error):
                    return False  # o documento já existe: é a resposta do CAS
                raise UniqueIndexViolation from error
            return True
        try:
            result = await table.update_one({"_id": id_, **rev_filter(expected_rev)}, {"$set": body})
        except DuplicateKeyError as error:
            raise UniqueIndexViolation from error
        return result.matched_count == 1

    async def collection_names(self, database: str) -> list[str]:
        """Os nomes das coleções de ``database``."""
        return list(await self._connect[database].list_collection_names())

    async def wipe(self, databases: Iterable[str], keep: frozenset[tuple[str, str]]) -> dict[str, int]:
        """Apaga toda coleção dos bancos ``databases``, menos as de ``keep`` = ``(banco, coleção)``; devolve ``{"banco.coleção": documentos}``.

        Só os bancos pedidos (o cluster pode ter outros). O cache de documentos é esvaziado.
        """
        dropped: dict[str, int] = {}
        for name in databases:
            database = self._connect[name]
            for table in await database.list_collection_names():
                if (name, table) in keep:
                    continue
                dropped[f"{name}.{table}"] = await database[table].count_documents({})
                await database.drop_collection(table)
        self.cache.clear()
        return dropped

    async def delete_doc_cas(self, id_, *, expected_rev: int, db_name: str, collection: str) -> bool:
        """Apaga o documento só se o ``rev`` guardado ainda é ``expected_rev`` (filtro atômico no servidor: ``_id`` + ``rev_filter``; com
        ``expected_rev`` 0 é ``_id`` + (``rev`` 0 OU sem o campo), o documento legado).

        O cache sai antes e DEPOIS do ``await``: uma leitura no meio da espera poria o documento de volta no cache."""
        key = f"{collection}:{db_name}:{id_}"
        self.cache.pop(key, None)
        result = await self._connect[collection][db_name].delete_one({"_id": str(id_), **rev_filter(expected_rev)})
        if result.deleted_count != 1:
            return False
        self.cache.pop(key, None)
        return True

    async def delete_data(self, id_, db_name: str, collection: str):
        key = f"{collection}:{db_name}:{id_}"
        self.cache.pop(key, None)
        result = await self._connect[collection][db_name].delete_one({"_id": str(id_)})
        self.cache.pop(key, None)  # de novo depois do ``await``, como em ``delete_doc_cas``
        return result

    async def delete_many(self, ids: Iterable[str], *, db_name: str, collection: str) -> int:
        """Apaga os documentos de ``ids`` (id ausente não é erro) e esvazia as chaves do cache; devolve quantos foram apagados."""
        unique = list(dict.fromkeys(str(i) for i in ids))
        for id_ in unique:
            self.cache.pop(f"{collection}:{db_name}:{id_}", None)
        if not unique:
            return 0
        result = await self._connect[collection][db_name].delete_many({"_id": {"$in": unique}})
        for id_ in unique:  # de novo depois do ``await``, como em ``delete_doc_cas``
            self.cache.pop(f"{collection}:{db_name}:{id_}", None)
        return int(result.deleted_count)


def update_values(d: dict, u: collections.abc.Mapping) -> dict:
    """Migra o documento salvo `u` para o modelo `d` (o modelo é alterado e devolvido; passe uma cópia).

    Só acrescenta e atualiza, nunca apaga: o valor salvo vence o padrão em qualquer tipo (inclusive listas), chaves
    novas do modelo ficam com o padrão e chaves removidas do modelo são preservadas. Nada do documento salvo é
    compartilhado com o resultado (cópia profunda).
    """
    for k, v in u.items():
        if isinstance(v, collections.abc.Mapping) and isinstance(d.get(k), collections.abc.Mapping):
            d[k] = update_values(d[k], v)
        else:
            d[k] = deepcopy(v)
    return d
