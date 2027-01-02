"""Servidores com dados em todas as coleções da retenção (``utils/guild_retention.py``): bots de verdade com o READY do disnake, banco de
verdade (``LocalDatabase`` ou o ``mongod`` do CI) e as respostas do Discord de mentira. O relógio é ``world.now``."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import disnake

from empiremuse import paths
from empiremuse.rules.guild_retention import MS_PER_DAY
from empiremuse.rules.playlist_cover import CoverState, name_hash, state_id, state_to_doc
from empiremuse.rules.radio import to_document
from empiremuse.utils.guild_retention import GuildRetention
from empiremuse.utils.music import session_store
from empiremuse.utils.music.playlist_cover_service import PlaylistCoverService
from empiremuse.utils.radio.premium import PremiumStore
from empiremuse.utils.radio.stations import StationStore
from empiremuse.utils.radio.store import RadioStore
from empiremuse.utils.servers import ServerStore
from tests.api.test_bot_not_in_server import gateway_ready
from tests.persistence.test_radio_store import make_radio
from tests.player.test_player_gateway import Pool, connection

NOW_S = 1_800_000_000
GID, NEAR = 1200000000000000012, 120000000000000001  # ``NEAR`` é começo do texto de ``GID``
OPEN, CLOSED = "a" * 20, "b" * 20  # capas: a segunda foi bloqueada pelo dono
COLLECTIONS = (
    "servers guilds radios radio_stations radio_favorites radio_custom_favorites playlist_covers cover_refs cover_blocklist "
    "cover_guilds banned_guilds premium guild_departures"
).split()


def http_error(status, code):
    kind = {403: disnake.Forbidden, 404: disnake.NotFound}.get(status, disnake.HTTPException)
    return kind(NS(status=status, reason=""), {"code": code, "message": ""})


GONE = http_error(404, 10004)


class RetentionPool(Pool):
    def __init__(self, database, mongo=None, *, erase=True):
        super().__init__()
        self.database, self.mongo_database = database, mongo
        self.config |= {"GUILD_DATA_RETENTION_DAYS": 90, "GUILD_DATA_ERASE": erase}
        self.guild_prefix_cache = {}
        self.servers = ServerStore(self)
        premium = PremiumStore(self)
        store = RadioStore(self, premium)
        self.radio = NS(
            jukebox=None,
            premium=premium,
            store=store,
            stations=StationStore(self, store),
            manager=NS(deactivate=AsyncMock()),
        )
        self.playlist_covers = PlaylistCoverService(self)
        self.time = NOW_S
        self.guild_retention = GuildRetention(self, wall_clock=lambda: self.time)

    async def bot(self, bot_id=900):
        """Um bot no ar e em nenhum servidor; para o Discord, ele não está em nenhum."""
        bot = self.add(bot_id)
        bot.bot_ready = True
        bot.fetch_guild = AsyncMock(side_effect=GONE)
        connection(bot, closed=False)
        await gateway_ready(bot)
        return bot

    def later(self, days):
        self.time += days * MS_PER_DAY // 1000

    async def put(self, collection, id_, doc, *, database="global"):
        await self.database.update_data(id_, dict(doc), db_name=collection, collection=database, cached=False)

    async def seed(self, guild_id):
        """Um documento (ou mais) do servidor em cada coleção, e uma sessão no disco e, com MongoDB, no banco."""
        gid, station = str(guild_id), f"{guild_id:024x}"
        for collection in ("servers", "guilds", "radio_favorites"):
            await self.put(collection, gid, {"rev": 1, "ver": 1, "migrated": {}})
        await self.put("guilds", gid, {"ver": 1}, database="900")
        await self.radio.premium.grant(guild_id, by=1)
        await self.radio.premium.reserve(guild_id)
        await self.put("radios", f"900:{gid}", {**to_document(make_radio(900, guild_id)), "enabled": True})
        await self.put("radios", f"901:{gid}", {"rev": 0})  # a que o esquema recusa também sai
        await self.put("radio_stations", station, {"guild_id": gid, "name": "Estação", "rev": 1})
        await self.put("radio_custom_favorites", f"{gid}:45", {"stations": [], "rev": 1})
        state = CoverState(guild_id, "jukebox", name_hash("Rock"), "c" * 32, OPEN, 1.0, 1.0)
        await self.put("playlist_covers", state_id(guild_id, "jukebox", "Rock"), state_to_doc(state))
        await self.put("cover_guilds", gid, {"status": "allowed", "changed_at": 1.0})
        await self.put("banned_guilds", gid, {"name": "Servidor", "banned_at": 1, "reason": ""})
        session_store.write_session_file(900, guild_id, b"{}")
        if self.mongo_database is not None:
            await self.put("900", gid, {"v": 1, "data": ""}, database=session_store.NEW_COLLECTION)

    async def seed_shared(self, *guild_ids):
        """As capas que os servidores dividem; o primeiro de ``guild_ids`` foi o primeiro a usá-las."""
        guilds = sorted(guild_ids)
        for key in (OPEN, CLOSED):
            ref = {"guilds": guilds, "first_guild": guild_ids[0], "first_at": 1.0, "changed_at": 1.0}
            await self.put("cover_refs", key, ref)
        await self.put("cover_blocklist", CLOSED, {"reason": "abuse", "blocked_at": 1.0, "guilds": guilds})

    async def docs(self, collection, database="global"):
        rows = await self.database.query_data(db_name=collection, collection=database)
        return {row["_id"]: {k: v for k, v in row.items() if k != "_id"} for row in rows}

    async def dump(self):
        """Tudo o que está guardado, menos as marcas."""
        stored = {name: await self.docs(name) for name in COLLECTIONS if name != "guild_departures"}
        stored["bot_guilds"] = await self.docs("guilds", "900")
        stored["sessions"] = await self.docs("900", session_store.NEW_COLLECTION)
        root = paths.RUNTIME_DIR / "local_database" / "player_sessions_json"
        stored["files"] = sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())
        return stored

    async def marks(self):
        return await self.docs("guild_departures")

    async def sweep(self):
        return await self.guild_retention.sweep()

    async def stored_of(self, guild_id):
        """O que a volta acha deste servidor, por coleção."""
        found = await self.guild_retention._scan()
        return {store: guilds[guild_id] for store, guilds in found.items() if guild_id in guilds}

    async def overdue(self, *guild_ids):
        """Os servidores com dados e a contagem já vencida."""
        for guild_id in guild_ids:
            await self.seed(guild_id)
        assert await self.sweep()
        self.later(91)


async def erases_only_the_due_server(pool):
    """O caminho inteiro, nos dois bancos: some tudo o que é do servidor e nada do vizinho, e o que fica é só o registro de moderação."""
    bot = await pool.bot()
    await pool.overdue(GID)
    await pool.seed(NEAR)
    await pool.seed_shared(GID, NEAR)
    pool.ready(bot, NEAR, [2])
    await pool.playlist_covers.load()
    pool.guild_prefix_cache[GID] = "!"
    await pool.servers._load(str(GID))

    assert await pool.sweep()

    left = await pool.dump()
    near, gid = str(NEAR), str(GID)
    assert left["premium"].pop(gid)["active"] == 0 and left["banned_guilds"].pop(gid)  # ficam, e a vaga da rádio voltou
    for name in ("servers", "guilds", "bot_guilds", "radio_favorites", "cover_guilds", "premium", "banned_guilds"):
        assert list(left[name]) == [near], name
    assert sorted(left["radios"]) == [f"900:{near}", f"901:{near}"]
    assert list(left["radio_stations"]) == [f"{NEAR:024x}"] and list(left["radio_custom_favorites"]) == [f"{near}:45"]
    assert list(left["playlist_covers"]) == [state_id(NEAR, "jukebox", "Rock")]
    assert left["files"] == [f"900/{near}.json", f"900/{near}.json.bak"]
    assert list(left["sessions"]) == ([near] if pool.mongo_database is not None else [])
    refs = {key: (ref["guilds"], ref["first_guild"]) for key, ref in left["cover_refs"].items()}
    assert refs == {OPEN: ([NEAR], 0), CLOSED: ([NEAR], GID)}
    assert left["cover_blocklist"][CLOSED] == {"reason": "abuse", "blocked_at": 1.0, "guilds": [NEAR]}
    assert await pool.marks() == {}
    assert GID not in pool.guild_prefix_cache and gid not in pool.servers._docs
    assert list(pool.playlist_covers.guilds) == [NEAR]
    assert {state.guild_id for state in pool.playlist_covers.states.values()} == {NEAR}
