"""Os dados de um servidor sem nenhum bot do pool: a marca de saída, a contagem de ``GUILD_DATA_RETENTION_DAYS`` e o apagamento.

Uma volta por dia, só com todos os bots prontos. ``global.guild_departures`` guarda, por servidor, quando a ausência foi vista e os bots
que a viram. Sem ``GUILD_DATA_ERASE`` a volta só conta: nada além das marcas é gravado. Com ela, cada servidor vencido tem a ausência provada de
novo (cada bot pergunta ao Discord) antes de sair, por id exato. O que falhar fica com a marca, e a volta seguinte retoma.

Ficam, de propósito: ``banned_guilds``, ``premium``, o registro de uso e os logs (prazo próprio), o servidor ``blocked`` em ``cover_guilds`` e o
primeiro servidor de uma capa bloqueada. Fora do alcance, com limpeza à mão (``docs/development.md``): as sessões do formato antigo, ``<bot>.guilds``
e as sessões no MongoDB de um bot que saiu da configuração, e o que ficou no ``local_database`` de antes do MongoDB.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any, NamedTuple, Optional

import disnake

from empiremuse.player.call import pool_in_guild
from empiremuse.rules.erasure import GLOBAL_DB
from empiremuse.rules.guild_retention import (
    Step,
    bot_ids,
    decide,
    favorite_guild,
    guild_key,
    plan_batch,
    radio_guild,
)
from empiremuse.utils.db import DBModel
from empiremuse.utils.music import session_store
from empiremuse.utils.music.playlist_cover_store import BLOCKLIST, GUILDS, REFS, STATES, CoverStore
from empiremuse.utils.radio.custom_favorites import CUSTOM_FAVORITES_DB
from empiremuse.utils.radio.favorites import FAVORITES_DB
from empiremuse.utils.radio.store import RADIOS_DB, STATIONS_COLLECTION, RadioNotFound

if TYPE_CHECKING:
    from empiremuse.utils.client import BotPool

logger = logging.getLogger(__name__)

MARKS_DB = "guild_departures"
SWEEP_INTERVAL_S = 24 * 60 * 60
RETRY_S = 10 * 60  # o pool ainda não está pronto, ou o banco falhou
REST_TIMEOUT_S = 10
GONE_CODES = frozenset({10004, 50001})  # Unknown Guild, Missing Access


class Store(NamedTuple):
    """Uma coleção com dados por servidor. ``label`` é o nome no log; ``guild_of`` lê o servidor do documento."""

    label: str
    database: str
    collection: str
    guild_of: Callable[[Mapping[str, Any]], Optional[int]]


def _by_id(doc: Mapping[str, Any]) -> Optional[int]:
    return guild_key(doc.get("_id"))


STORES = (
    Store("servers", GLOBAL_DB, DBModel.servers, _by_id),
    Store("guilds", GLOBAL_DB, DBModel.guilds, _by_id),
    Store("radios", GLOBAL_DB, RADIOS_DB, lambda doc: radio_guild(doc.get("_id"))),
    Store("radio_stations", GLOBAL_DB, STATIONS_COLLECTION, lambda doc: guild_key(doc.get("guild_id"))),
    Store("radio_favorites", GLOBAL_DB, FAVORITES_DB, _by_id),
    Store("radio_custom_favorites", GLOBAL_DB, CUSTOM_FAVORITES_DB, lambda doc: favorite_guild(doc.get("_id"))),
)
COVERS = Store("covers", GLOBAL_DB, "covers", _by_id)  # as quatro coleções do ``CoverStore``, que as lê e limpa
BOT_GUILDS, SESSIONS, SESSION_FILES = "bot_guilds", "sessions", "session_files"  # um ``Store`` por bot

# As outras coleções do banco global: sem dados por servidor, com prazo próprio, ou guardadas de propósito (ADR-0010)
NOT_ERASED = frozenset(
    (
        "global default users panel_sessions user_playlists user_connections radio_user radio_control radio_resolved radio_hits "
        "stations_health migrations track_counts track_hidden track_blocklist cover_usage "
        "usage_events banned_users banned_guilds premium "
        "migration_backup config_backup"  # de instalações antigas: limpeza à mão (docs/development.md)
    ).split()
)
KNOWN = NOT_ERASED | {store.collection for store in STORES} | {STATES, REFS, BLOCKLIST, GUILDS, MARKS_DB}

Found = dict[Store, dict[int, list[str]]]  # por coleção e servidor, os ids exatos


class GuildRetention:
    def __init__(self, pool: BotPool, *, wall_clock: Callable[[], float] = time.time) -> None:
        self.pool = pool
        self._wall_clock = wall_clock
        self._alive_at = wall_clock()  # a última volta completa, ou o último aviso de que não há uma

    # ------------------------------------------------------------------ a volta

    async def sweep(self) -> bool:
        """Uma volta. ``False``: o pool não está pronto, e nada foi lido nem gravado. Uma falha de leitura levanta antes de qualquer decisão."""
        pool_bots = self.pool.get_all_bots()
        if not pool_bots or self.pool.failed_bots or not all(bot.bot_ready for bot in pool_bots):
            return False
        bots = bot_ids(bot.user.id for bot in pool_bots)
        await self._warn_unknown()
        found = await self._scan()
        marks = await self._marks()
        owners = {guild_id for guilds in found.values() for guild_id in guilds}
        steps: dict[int, Step] = {}
        for guild_id in sorted(owners | marks.keys()):
            async with self.pool.servers.guild_lock(guild_id):
                if guild_id not in owners:
                    await self._drop_mark(guild_id)
                    continue
                step = steps[guild_id] = self._decide(guild_id, marks.get(guild_id), bots)
                if step is Step.CLEAR:
                    await self._drop_mark(guild_id)
                elif step is Step.MARK:
                    await self._save_mark(guild_id, {"left_at": self._now_ms(), "bots": bots})
                elif step in (Step.WAIT, Step.DUE) and marks[guild_id]["bots"] != bots:
                    await self._save_mark(guild_id, {"bots": bots})  # o pool mudou: a contagem segue
            await asyncio.sleep(0)  # o banco local grava no laço de eventos: os outros entram entre os servidores
        due = sorted((g for g, step in steps.items() if step is Step.DUE), key=lambda g: marks[g]["left_at"])
        self._log_totals(found, steps, len(due))
        if due and self.pool.config.get("GUILD_DATA_ERASE") is True:
            await self._erase_due(due, len(owners), found, bots)
        self._alive_at = self._wall_clock()
        return True

    def warn_if_stalled(self) -> None:
        """Depois de uma volta que não saiu: um aviso a cada ``SWEEP_INTERVAL_S`` sem nenhuma completa, só com totais."""
        if (now := self._wall_clock()) - self._alive_at < SWEEP_INTERVAL_S:
            return
        self._alive_at = now
        bots = self.pool.get_all_bots()
        logger.warning(
            "Retenção dos servidores: nenhuma volta completa há 24 h (%d bots, %d prontos, %d que não subiram)",
            len(bots),
            sum(bool(bot.bot_ready) for bot in bots),
            len(self.pool.failed_bots),
        )

    async def _warn_unknown(self) -> None:
        """Uma coleção nova que não está em nenhuma lista ficaria guardada para sempre sem ninguém saber."""
        try:
            names = await self.pool.database.collection_names(GLOBAL_DB)
        except Exception as error:  # noqa: BLE001 - é só um aviso: a volta segue
            logger.warning("Retenção dos servidores: coleções não listadas (%s)", type(error).__name__)
            return
        if unknown := sorted(name for name in names if name not in KNOWN and not name.startswith("system.")):
            logger.warning(
                "Retenção dos servidores: coleções fora das listas (STORES ou NOT_ERASED): %s", ", ".join(unknown)
            )

    def _decide(self, guild_id: int, mark: Optional[Mapping[str, Any]], bots: list[str]) -> Step:
        return decide(
            pool_in_guild(self.pool, guild_id),
            mark,
            bots=bots,
            now_ms=self._now_ms(),
            days=self.pool.config["GUILD_DATA_RETENTION_DAYS"],
        )

    def _now_ms(self) -> int:
        return int(self._wall_clock() * 1000)

    @staticmethod
    def _log_totals(found: Found, steps: Mapping[int, Step], due: int) -> None:
        """Só totais: nenhum id nem nome."""
        absent = {guild_id for guild_id, step in steps.items() if step in (Step.MARK, Step.WAIT, Step.DUE)}
        documents: Counter[str] = Counter()
        for store, guilds in found.items():
            documents[store.label] += sum(len(ids) for guild_id, ids in guilds.items() if guild_id in absent)
        logger.info(
            "Retenção dos servidores: %d com dados, %d sem nenhum bot (%d vencidos); documentos destes: %s",
            len(steps),
            len(absent),
            due,
            _counts(documents),
        )

    # ------------------------------------------------------------------ o apagamento

    async def _erase_due(self, due: list[int], stored: int, found: Found, bots: list[str]) -> None:
        batch = plan_batch(due, stored)
        if not batch:
            logger.error(
                "Retenção dos servidores: %d vencidos de %d com dados parece engano; nada foi apagado", len(due), stored
            )
            return
        for guild_id in batch:
            mine = {store: guilds[guild_id] for store, guilds in found.items() if guild_id in guilds}
            if await self._proven_gone(guild_id):
                await self._erase(guild_id, mine, bots)

    async def _erase(self, guild_id: int, mine: Mapping[Store, list[str]], bots: list[str]) -> None:
        """Apaga, relê e tira a marca. Nunca levanta por falha, para não esconder os outros servidores nem repetir a volta antes da hora; a linha
        de auditoria sai sempre que algo pode ter sido tocado, também num corte (o desligamento)."""
        counts: Counter[str] = Counter()
        failed: list[str] = []
        status: Optional[str] = "PENDING"
        try:
            async with self.pool.servers.guild_lock(guild_id):
                # relida: quem voltou e saiu de novo durante as perguntas recomeça a contagem
                if self._decide(guild_id, await self._ask("find_doc", guild_id), bots) is not Step.DUE:
                    status = None
                    return
                for store, ids in mine.items():
                    try:
                        await self._delete(store, guild_id, ids)
                        counts[store.label] += len(ids)
                    except Exception as error:  # noqa: BLE001 - uma coleção que falha não segura as outras; a marca fica
                        logger.warning("Retenção dos servidores: falha em %s (%s)", store.label, type(error).__name__)
                        failed.append(store.label)
                self._forget(guild_id)
                if not failed and not any(guild_id in guilds for guilds in (await self._scan()).values()):
                    await self._drop_mark(guild_id)
                    status = "OK"
        except Exception as error:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Retenção dos servidores: apagamento não terminado (%s)", type(error).__name__)
        finally:
            if status is not None:
                # ``empiremuse_emit``: o agregador de logs junta WARNING de mesmo template, e cada servidor precisa da linha dele
                logger.warning(
                    "guild_erasure guild=%s status=%s %s failed=%s",
                    guild_id,
                    status,
                    _counts(counts),
                    ",".join(failed) or "-",
                    extra={"empiremuse_emit": True},
                )

    async def _proven_gone(self, guild_id: int) -> bool:
        """Cada bot do pool pergunta ao Discord: só "não existe" ou "sem acesso" de todos prova a ausência."""
        bots = self.pool.get_all_bots()
        for bot in bots:
            try:
                async with asyncio.timeout(REST_TIMEOUT_S):
                    await bot.fetch_guild(guild_id, with_counts=False)
                return False
            except (disnake.NotFound, disnake.Forbidden) as error:
                if error.code not in GONE_CODES:
                    return False
            except Exception as error:  # noqa: BLE001 - sem resposta não há prova
                logger.warning("Retenção dos servidores: ausência não conferida (%s)", type(error).__name__)
                return False
        return bool(bots)

    async def _delete(self, store: Store, guild_id: int, ids: list[str]) -> None:
        database, where = self.pool.database, {"db_name": store.collection, "collection": store.database}
        if store.label == "radios":
            for radio in ids:
                await self._delete_radio(radio)
        elif store.label == "radio_stations":
            async with self.pool.radio.store.station_lock(guild_id):
                await database.delete_many(ids, **where)
        elif store.label == COVERS.label:
            if (covers := getattr(self.pool, "playlist_covers", None)) is not None:
                await covers.forget_guild(guild_id)
            else:
                await CoverStore(database).forget_guild(guild_id, self._wall_clock())
        elif store.label in (SESSIONS, SESSION_FILES):
            await self._delete_session(store, guild_id)
        else:
            await database.delete_many(ids, **where)

    async def _delete_radio(self, radio: str) -> None:
        """Pela porta das rádios, que devolve a vaga do premium; a que o esquema recusa sai pelo id."""
        await self.pool.radio.manager.deactivate(radio)
        try:
            await self.pool.radio.store.delete(radio)
        except RadioNotFound:
            await self.pool.database.delete_many([radio], db_name=RADIOS_DB, collection=GLOBAL_DB)

    async def _delete_session(self, store: Store, guild_id: int) -> None:
        from empiremuse.cogs.player_resume import session_lock  # importação tardia: o cog importa o cliente do bot

        async with session_lock(self.pool, int(store.collection), guild_id):
            if store.label == SESSIONS:
                await session_store.delete_mongo_session(self.pool.mongo_database, store.collection, guild_id)
            else:
                await asyncio.to_thread(session_store.delete_local_session, store.collection, guild_id)

    def _forget(self, guild_id: int) -> None:
        """As cópias em memória; as dos documentos saem com o ``delete_many``, e as das capas no serviço delas."""
        self.pool.servers.forget(guild_id)
        self.pool.guild_prefix_cache.pop(guild_id, None)
        self.pool.radio.stations._forget_count(guild_id)

    # ------------------------------------------------------------------ leituras

    async def _scan(self) -> Found:
        """Tudo o que está guardado por servidor. Qualquer falha levanta: uma leitura parcial nunca vira "não há nada"."""
        database, mongo = self.pool.database, self.pool.mongo_database
        bots = [str(bot.user.id) for bot in self.pool.get_all_bots()]
        found: Found = {}
        for store in (*STORES, *(Store(BOT_GUILDS, bot_id, DBModel.guilds, _by_id) for bot_id in bots)):
            found[store] = await self._read(database, store)
        if mongo is not None:
            for bot_id in bots:
                store = Store(SESSIONS, session_store.NEW_COLLECTION, bot_id, _by_id)  # um banco, uma coleção por bot
                found[store] = await self._read(mongo, store)
        for bot_id, guilds in (await asyncio.to_thread(self._session_files)).items():
            found[Store(SESSION_FILES, "", bot_id, _by_id)] = {guild_id: [str(guild_id)] for guild_id in guilds}
        covers = found[COVERS] = {}
        for guild_id, doc_id in await CoverStore(database).traces():
            covers.setdefault(guild_id, []).append(doc_id)
        return found

    @staticmethod
    async def _read(database: Any, store: Store) -> dict[int, list[str]]:
        fields = {"_id": 1, "guild_id": 1}
        docs = await database.query_data(db_name=store.collection, collection=store.database, projection=fields)
        guilds: dict[int, list[str]] = {}
        for doc in docs:
            if (guild_id := store.guild_of(doc)) is not None:
                guilds.setdefault(guild_id, []).append(str(doc["_id"]))
        return guilds

    @staticmethod
    def _session_files() -> dict[str, list[int]]:
        return {str(bot_id): session_store.stored_guild_ids(bot_id) for bot_id in session_store.stored_bot_ids()}

    # ------------------------------------------------------------------ as marcas

    async def returned(self, guild_id: int) -> None:
        """Um bot entrou no servidor: a contagem acaba. Uma falha fica para a próxima volta, que vê o bot lá."""
        try:
            async with self.pool.servers.guild_lock(guild_id):
                await self._drop_mark(guild_id)
        except Exception as error:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Retenção dos servidores: marca não retirada (%s)", type(error).__name__)

    async def _marks(self) -> dict[int, dict[str, Any]]:
        return {
            guild_id: doc
            for doc in await self._ask("query_data")
            if (guild_id := guild_key(doc.get("_id"))) is not None
        }

    async def _save_mark(self, guild_id: int, fields: dict[str, Any]) -> None:
        await self._ask("update_data", guild_id, fields, cached=False)

    async def _drop_mark(self, guild_id: int) -> None:
        await self._ask("delete_many", [str(guild_id)])

    async def _ask(self, method: str, *args: Any, **kwargs: Any) -> Any:
        return await getattr(self.pool.database, method)(*args, db_name=MARKS_DB, collection=GLOBAL_DB, **kwargs)


def _counts(counts: Mapping[str, int]) -> str:
    return " ".join(f"{label}={count}" for label, count in counts.items())


async def sweep_forever(retention: GuildRetention, *, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep) -> None:
    """Uma volta por dia; com o pool ainda subindo ou uma falha, outra tentativa logo depois."""
    while True:
        try:
            done = await retention.sweep()
        except Exception as error:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Retenção dos servidores: a volta falhou (%s)", type(error).__name__)
            done = False
        if not done:
            retention.warn_if_stalled()
        await sleep(SWEEP_INTERVAL_S if done else RETRY_S)
