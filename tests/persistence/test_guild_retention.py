"""Retenção dos dados de um servidor sem bots (T-1253): os controles T1 a T9 do modelo de ameaças, no ``LocalDatabase``. O mesmo caminho
inteiro roda no MongoDB em ``test_mongo_integracao.py``."""

import asyncio
import logging
from unittest.mock import AsyncMock

import pytest

from empiremuse import config_loader
from empiremuse.utils import guild_retention
from empiremuse.utils.db import LocalDatabase
from empiremuse.utils.guild_retention import RETRY_S, SWEEP_INTERVAL_S, sweep_forever
from tests.player.test_player_gateway import event
from tests.support.retention_world import (
    CLOSED,
    GID,
    GONE,
    NEAR,
    NOW_S,
    OPEN,
    RetentionPool,
    erases_only_the_due_server,
    http_error,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]


@pytest.fixture
def pool(tmp_path, monkeypatch):
    monkeypatch.setenv("EMPIREMUSE_HOME", str(tmp_path))
    return RetentionPool(LocalDatabase(str(tmp_path / "db")))


async def untouched(pool, before):
    assert await pool.dump() == before
    return await pool.marks()


# ---------------------------------------------------------------------- contagem


async def test_count_mode_writes_only_the_marks_and_logs_only_totals(pool, caplog):
    """T9 e o item 3 do contrato: vencido ou não, nada sai, e o log não tem id nem nome."""
    caplog.set_level(logging.INFO)
    pool.config["GUILD_DATA_ERASE"] = False
    bot = await pool.bot()
    await pool.seed(GID)
    await pool.seed_shared(GID)
    before = await pool.dump()

    assert await pool.sweep()
    marks = await untouched(pool, before)
    assert list(marks) == [str(GID)] and set(marks[str(GID)]) == {"left_at", "pool"}
    assert marks[str(GID)]["left_at"] == NOW_S * 1000  # a contagem nunca começa no passado

    pool.later(91)
    assert await pool.sweep()
    assert await untouched(pool, before) == marks
    bot.fetch_guild.assert_not_awaited()
    lines = [r.getMessage() for r in caplog.records if r.name == guild_retention.__name__]
    assert len(lines) == 2 and "1 sem nenhum bot (1 vencidos)" in lines[1] and "servers=1" in lines[1]
    for secret in (str(GID), "900", "Servidor", "Estação"):
        assert not any(secret in line for line in lines)


@pytest.mark.parametrize("sessions_in_database", [False, True])
async def test_the_deletion_takes_the_server_out_of_every_store_and_nothing_of_the_neighbour(
    pool, caplog, sessions_in_database
):
    """T3, T5 (caches) e T9 (a linha de auditoria)."""
    pool.mongo_database = pool.database if sessions_in_database else None
    await erases_only_the_due_server(pool)

    (audit,) = [r.getMessage() for r in caplog.records if "guild_erasure" in r.getMessage()]
    assert audit.startswith(f"guild_erasure guild={GID} status=OK servers=1") and audit.endswith("failed=-")
    assert str(NEAR) not in audit.replace(str(GID), "") and "Servidor" not in audit


async def test_malformed_keys_are_never_read_as_a_server(pool):
    """T3."""
    await pool.bot()
    odd = ("", f"0{GID}", f"{GID}:", f":{GID}", f"x:{GID}", f"{GID}:1:2")
    for collection in ("servers", "radios", "radio_custom_favorites", "playlist_covers", "cover_guilds"):
        for key in odd:
            await pool.put(collection, key, {"rev": 1, "status": "allowed"})
    await pool.put("radio_stations", "s", {"guild_id": f"0{GID}"})
    await pool.overdue(GID)

    assert await pool.sweep()

    left = await pool.dump()
    assert set(left["servers"]) == set(left["radios"]) == set(left["radio_custom_favorites"]) == set(odd)
    assert set(left["playlist_covers"]) == set(left["cover_guilds"]) == set(odd)
    assert list(left["radio_stations"]) == ["s"] and await pool.marks() == {}


# ---------------------------------------------------------------------- T1: a ausência provada


@pytest.mark.parametrize("down", ["not_ready", "failed", "no_bots"])
async def test_no_sweep_while_a_bot_is_missing(pool, down):
    await pool.bot()
    other = await pool.bot(950)
    await pool.overdue(GID)
    before, marks = await pool.dump(), await pool.marks()
    if down == "not_ready":
        other.bot_ready = False
    elif down == "failed":
        pool.failed_bots["TOKEN_RESERVE_2"] = "token inválido"
    else:
        pool.bots.clear()

    assert await pool.sweep() is False
    assert await untouched(pool, before) == marks


@pytest.mark.parametrize("marked", [False, True])
async def test_a_shard_down_neither_marks_nor_deletes(pool, marked):
    await pool.bot()
    other = await pool.bot(950)
    await (pool.overdue if marked else pool.seed)(GID)
    before, marks = await pool.dump(), await pool.marks()
    await event(other, "shard_disconnect", 0)

    assert await pool.sweep()
    assert await untouched(pool, before) == marks


async def test_a_server_discord_calls_unavailable_is_still_there(pool):
    bot = await pool.bot()
    await pool.overdue(GID)
    before = await pool.dump()
    pool.ready(bot, GID, [1]).unavailable = True

    assert await pool.sweep()
    assert await untouched(pool, before) == {}


@pytest.mark.parametrize(
    "answer",
    [
        None,
        http_error(500, 0),
        http_error(404, 0),
        http_error(403, 40001),
        http_error(401, 0),
        TimeoutError(),
        OSError(),
    ],
    ids=["200", "500", "404_of_a_proxy", "403_other", "401", "timeout", "network"],
)
async def test_any_other_answer_of_discord_keeps_the_server(pool, answer):
    """O primeiro bot não vê o servidor; o segundo precisa dizer o mesmo."""
    await pool.bot()
    other = await pool.bot(950)
    await pool.overdue(GID)
    before, marks = await pool.dump(), await pool.marks()
    other.fetch_guild = AsyncMock(side_effect=answer)

    assert await pool.sweep()
    assert await untouched(pool, before) == marks


async def test_discord_that_never_answers_keeps_the_server(pool, monkeypatch):
    monkeypatch.setattr(guild_retention, "REST_TIMEOUT_S", 0)
    bot = await pool.bot()
    await pool.overdue(GID)
    before = await pool.dump()

    async def hang(*_args, **_kwargs):
        await asyncio.Event().wait()

    bot.fetch_guild = hang
    assert await pool.sweep()
    assert list(await untouched(pool, before)) == [str(GID)]


async def test_no_access_to_the_server_proves_the_absence_too(pool):
    bot = await pool.bot()
    await pool.overdue(GID)
    bot.fetch_guild = AsyncMock(side_effect=http_error(403, 50001))
    assert await pool.sweep()
    assert (await pool.dump())["servers"] == {} and await pool.marks() == {}


# ---------------------------------------------------------------------- T2, T8: a marca


@pytest.mark.parametrize("bad", [{"pool": "outro"}, {"left_at": 5}, {"left_at": "ontem"}, {"left_at": 10**15}])
async def test_a_mark_of_another_pool_or_with_an_absurd_date_restarts_now(pool, bad):
    await pool.bot()
    await pool.overdue(GID)
    mark = (await pool.marks())[str(GID)]
    await pool.put("guild_departures", GID, {**mark, **bad})
    before = await pool.dump()

    assert await pool.sweep()
    assert await untouched(pool, before) == {str(GID): {**mark, "left_at": pool.time * 1000}}


# ---------------------------------------------------------------------- T4: o servidor volta


async def test_a_server_that_comes_back_loses_the_mark(pool):
    bot = await pool.bot()
    await pool.overdue(GID)
    await event(bot, "guild_join", pool.ready(bot, GID, [1]))
    assert await pool.marks() == {}


@pytest.mark.parametrize("leaves_again", [False, True])
async def test_a_server_that_comes_back_before_the_deletion_starts_is_kept(pool, leaves_again):
    bot = await pool.bot()
    await pool.overdue(GID)
    before = await pool.dump()

    async def back(*_args, **_kwargs):
        guild = pool.ready(bot, GID, [1])
        await event(bot, "guild_join", guild)
        if leaves_again:
            bot._connection._remove_guild(guild)
        raise GONE

    bot.fetch_guild = back
    assert await pool.sweep()
    assert await untouched(pool, before) == {}


async def test_a_deletion_that_started_finishes_and_the_server_starts_clean(pool, monkeypatch):
    bot = await pool.bot()
    await pool.overdue(GID)
    delete = pool.database.delete_many

    async def joined(ids, **where):
        if where["db_name"] == "servers":
            bot.dispatch("guild_join", pool.ready(bot, GID, [1]))
            await asyncio.sleep(0)
        return await delete(ids, **where)

    monkeypatch.setattr(pool.database, "delete_many", joined)
    assert await pool.sweep()
    left = await pool.dump()
    assert left.pop("premium") and left.pop("banned_guilds") and not any(left.values())
    assert await pool.marks() == {}


# ---------------------------------------------------------------------- T5, T7: o que volta e o que falha


async def test_a_late_write_keeps_the_mark_and_the_next_sweep_takes_it(pool, monkeypatch, caplog):
    await pool.bot()
    await pool.overdue(GID)
    erase = pool.guild_retention._erase

    async def then_a_late_save(*args):
        result = await erase(*args)
        await pool.put("radio_favorites", GID, {"rev": 2})
        return result

    with monkeypatch.context() as patch:
        patch.setattr(pool.guild_retention, "_erase", then_a_late_save)
        assert await pool.sweep()
    assert list(await pool.marks()) == [str(GID)] and "status=PENDING" in caplog.text

    assert await pool.sweep()
    assert (await pool.dump())["radio_favorites"] == {} and await pool.marks() == {}


async def test_a_store_that_fails_keeps_the_mark_and_the_next_sweep_resumes(pool, caplog):
    await pool.bot()
    await pool.overdue(GID)
    delete = pool.radio.store.delete  # a terceira coleção
    pool.radio.store.delete = AsyncMock(side_effect=OSError("segredo"))

    assert await pool.sweep()
    left = await pool.dump()
    assert left["servers"] == {} and left["radio_favorites"] == {} and len(left["radios"]) == 2
    assert list(await pool.marks()) == [str(GID)]
    assert "status=PENDING" in caplog.text and "failed=radios" in caplog.text and "segredo" not in caplog.text

    pool.radio.store.delete = delete
    assert await pool.sweep()
    assert (await pool.dump())["radios"] == {} and await pool.marks() == {}


async def test_without_the_second_read_the_mark_stays(pool, monkeypatch):
    await pool.bot()
    await pool.overdue(GID)
    scan, reads = pool.guild_retention._scan, []

    async def once():
        reads.append(1)
        if len(reads) > 1:
            raise OSError
        return await scan()

    monkeypatch.setattr(pool.guild_retention, "_scan", once)
    assert await pool.sweep()
    assert list(await pool.marks()) == [str(GID)]


async def test_a_failed_read_decides_nothing(pool, monkeypatch):
    await pool.bot()
    await pool.overdue(GID)
    before, marks = await pool.dump(), await pool.marks()
    with monkeypatch.context() as patch:
        patch.setattr("empiremuse.utils.guild_retention.CoverStore.traces", AsyncMock(side_effect=OSError))
        with pytest.raises(OSError):
            await pool.sweep()
    assert await untouched(pool, before) == marks


# ---------------------------------------------------------------------- T6: o engano em massa


@pytest.mark.parametrize(("present", "erased"), [(20, 0), (21, 20)])
async def test_a_mass_mistake_deletes_nothing_and_a_large_batch_is_capped(pool, caplog, present, erased):
    bot = await pool.bot()
    due = range(GID, GID + 21)
    for guild_id in due:
        await pool.put("servers", guild_id, {"rev": 1})
    assert await pool.sweep()
    pool.later(91)
    for guild_id in range(NEAR, NEAR + present):
        await pool.put("servers", guild_id, {"rev": 1})
        pool.ready(bot, guild_id, [1])

    assert await pool.sweep()
    assert len((await pool.dump())["servers"]) == 21 + present - erased
    assert any(record.levelno == logging.ERROR for record in caplog.records) is not bool(erased)


# ---------------------------------------------------------------------- o que fica


async def test_a_server_with_only_the_moderation_records_left_is_finished(pool):
    """O primeiro servidor de uma capa bloqueada e o bloqueio do servidor ficam, e a volta não os tenta para sempre."""
    bot = await pool.bot()
    await pool.seed_shared(GID)
    await pool.put("cover_guilds", GID, {"status": "blocked", "changed_at": 1.0})
    assert await pool.sweep()
    pool.later(91)
    assert await pool.sweep()

    left = await pool.dump()
    assert (left["cover_refs"][CLOSED]["guilds"], left["cover_refs"][CLOSED]["first_guild"]) == ([], GID)
    assert (left["cover_refs"][OPEN]["guilds"], left["cover_refs"][OPEN]["first_guild"]) == ([], 0)
    assert left["cover_blocklist"][CLOSED]["guilds"] == [] and left["cover_guilds"][str(GID)]["status"] == "blocked"
    assert (await pool.playlist_covers.origin(OPEN)).first_guild == 0  # lida como apagada, não descartada
    assert await pool.marks() == {}

    bot.fetch_guild.reset_mock()
    pool.later(91)
    assert await pool.sweep()
    assert await untouched(pool, left) == {}
    bot.fetch_guild.assert_not_awaited()


# ---------------------------------------------------------------------- a tarefa e a configuração


async def test_the_task_sweeps_once_a_day_and_tries_again_soon_after_a_failure(pool, caplog):
    results, waits = iter([False, OSError("segredo"), True]), []
    pool.guild_retention.sweep = AsyncMock(side_effect=results)

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 3:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await sweep_forever(pool.guild_retention, sleep=sleep)
    assert waits == [RETRY_S, RETRY_S, SWEEP_INTERVAL_S] and "segredo" not in caplog.text


async def test_a_mark_that_could_not_be_removed_never_breaks_the_join(pool, caplog):
    pool.database.delete_many = AsyncMock(side_effect=OSError("segredo"))
    await pool.guild_retention.returned(GID)
    assert "marca não retirada (OSError)" in caplog.text and "segredo" not in caplog.text


@pytest.mark.parametrize(
    ("days", "erase", "expected", "warnings"),
    [
        (None, None, (90, False), 0),
        ("", "", (90, False), 0),
        ("120", "true", (120, True), 0),
        ("7", "false", (30, False), 0),
        ("noventa", "sim", (90, False), 2),
    ],
)
async def test_the_settings_fall_back_to_counting(monkeypatch, tmp_path, caplog, days, erase, expected, warnings):
    monkeypatch.chdir(tmp_path)
    for key, value in (("GUILD_DATA_RETENTION_DAYS", days), ("GUILD_DATA_ERASE", erase)):
        monkeypatch.delenv(key, raising=False)
        if value is not None:
            monkeypatch.setenv(key, value)
    config = config_loader.load_config()
    assert (config["GUILD_DATA_RETENTION_DAYS"], config["GUILD_DATA_ERASE"]) == expected
    assert caplog.text.count("inválido: vale o padrão") == warnings
