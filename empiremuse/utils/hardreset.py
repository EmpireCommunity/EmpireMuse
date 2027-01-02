"""``hardreset`` (só dono, só prefixo): apaga o banco do bot inteiro, MENOS o premium (``global.premium``), as listas de banimento (``global.banned_users`` e ``global.banned_guilds``) e as músicas escondidas das mais tocadas (``global.track_hidden``) e as bloqueadas (``global.track_blocklist``), e esquece o que está em memória.

A ordem importa: para as rádios (senão o ticker as religa e o runner regrava o estado), apaga, esquece os caches e para as rádios de novo
(uma partida em andamento pode ter terminado no meio). Só os bancos do próprio bot são tocados: ``global``, as sessões e um banco por bot
(o id dele); o cluster pode ter outros e eles não são listados nem apagados.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from empiremuse.utils.db import DBModel
from empiremuse.utils.music import session_store
from empiremuse.utils.music.audio_sources import spotify_profile
from empiremuse.utils.radio.premium import GLOBAL_DB, PREMIUM_DB
from empiremuse.utils.track_blocklist import BLOCKLIST_DB
from empiremuse.utils.track_counts import HIDDEN_DB

if TYPE_CHECKING:
    from empiremuse.utils.client import BotPool

logger = logging.getLogger(__name__)

# Sobrevivem: o premium, as DUAS listas de banimento (só ``unbanuser`` e o desban de servidor encerram uma sanção; apagar o banco não pode)
# e as músicas que o dono escondeu das mais tocadas ou bloqueou (só ele as mostra de novo).
KEEP = frozenset(
    {
        (GLOBAL_DB, PREMIUM_DB),
        (GLOBAL_DB, DBModel.banned_users),
        (GLOBAL_DB, DBModel.banned_guilds),
        (GLOBAL_DB, HIDDEN_DB),
        (GLOBAL_DB, BLOCKLIST_DB),
    }
)
SCROBBLES_DB = "scrobbles"  # sempre no banco local, mesmo com o MongoDB (cogs/lastfm.py)


@dataclass(frozen=True)
class HardResetReport:
    tables: int
    documents: int
    session_files: int


def _bot_ids(pool: BotPool) -> list[str]:
    return sorted({str(bot.user.id) for bot in pool.get_all_bots() if getattr(bot, "user", None) is not None})


async def _remove_session_files(pool: BotPool, bot_ids: list[str]) -> int:
    """Cada sessão sai na vez dela: a cifra da subida não pode regravar depois o que já saiu."""
    from empiremuse.cogs.player_resume import session_lock  # importação tardia: o cog importa o cliente do bot

    removed = 0
    for bot_id in bot_ids:
        folder = session_store.sessions_dir(bot_id)
        if not folder.is_dir():
            continue
        removed += sum(1 for item in folder.iterdir() if item.is_file())
        for guild_id in session_store.stored_guild_ids(bot_id):
            async with session_lock(pool, int(bot_id), guild_id):
                session_store.delete_local_session(bot_id, guild_id)
        shutil.rmtree(folder, ignore_errors=True)
    return removed


async def _stop_radios(pool: BotPool) -> None:
    manager = pool.radio.manager
    await manager.stop_radios(manager.known_radios(), destroy_players=True)


def _forget_memory(pool: BotPool) -> None:
    pool.radio.forget_all()
    pool.similar_songs.forget_all()
    pool.deezer_songs.forget_all()
    pool.servers.forget_all()
    pool.user_prefix_cache.clear()
    pool.guild_prefix_cache.clear()
    spotify_profile.forget_person()
    if (counts := getattr(pool, "track_counts", None)) is not None:
        counts.forget_all()
    sessions = getattr(pool, "panel_sessions", None)
    if sessions is not None:  # sessões do painel e da API: memória e coleção (ou arquivo local) saem juntas
        sessions.forget_all()


async def hard_reset(pool: BotPool, *, author_id: int, now: datetime | None = None) -> HardResetReport:
    """Apaga tudo menos o que está em ``KEEP`` e devolve as contagens; grava uma linha no log (quem, quando, quantos)."""
    when = now or datetime.now(timezone.utc)
    bot_ids = _bot_ids(pool)
    await _stop_radios(pool)
    local = getattr(pool, "local_database", None)
    databases = ["global", session_store.NEW_COLLECTION, *bot_ids]
    if local is pool.database:  # sem MongoDB: os scrobbles estão no mesmo motor
        databases.append(SCROBBLES_DB)
    counts = getattr(pool, "track_counts", None)
    try:
        if counts is not None:  # uma contagem que ainda grava recriaria o que o apagamento leva
            await counts.hold()
        dropped = await pool.database.wipe(databases, KEEP)
        if local is not None and local is not pool.database:
            dropped.update(await local.wipe([SCROBBLES_DB], frozenset()))
        files = await _remove_session_files(pool, bot_ids)
        _forget_memory(pool)
    except BaseException:
        if counts is not None:  # parte pode ter sido apagada: a memória da contagem sai
            counts.forget_all()
        raise
    finally:
        if counts is not None:  # cancelado, com erro ou não, a contagem nunca fica parada
            counts.release()
    await _stop_radios(pool)
    report = HardResetReport(tables=len(dropped), documents=sum(dropped.values()), session_files=files)
    logger.warning(
        "hardreset: autor=%s em=%s tabelas=%d documentos=%d arquivos_de_sessao=%d",
        author_id,
        when.isoformat(timespec="seconds"),
        report.tables,
        report.documents,
        report.session_files,
    )
    return report
