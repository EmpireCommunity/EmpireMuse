"""T-1258: as filas salvas e as sessões do player cifradas no disco (ADR-0009, "Arquivos no disco").

Um teste por ameaça (chave errada ou ausente, queda no meio, texto puro em temporário, apagado que volta, arquivo trocado de dono) e por ponto
do contrato (a: um arquivo não para os outros; b: apagamento parcial; c: as vezes; d: texto puro nunca por cima; e: tetos; f: a passada).
"""

import asyncio
import logging
import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from empiremuse.cogs import player_resume
from empiremuse.rules.erasure import ErasureStatus
from empiremuse.serialization.schema import SchemaError
from empiremuse.utils import hardreset, seal_pass, sealed_files
from empiremuse.utils.data_cipher import DecryptFailed, associated_data
from empiremuse.utils.music import saved_queue, session_store
from empiremuse.utils.music.errors import GenericError
from empiremuse.utils.user_locks import UserLocks
from tests.persistence.test_erasure_player_sessions import ESPERADO, Mundo, marcadas, sessao
from tests.support.erasure_world import ALVO
from tests.support.formatos_reais import BOT_ID, SERVIDOR, cog_de_sessoes
from tests.support.sealed import KEY, LOST_KEY, OLD_KEY, session_at, use_key
from tests.support.sessoes import faixa_info, sessao_minima

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

MEMBER, OTHER = 45, 145
GUILD_2 = SERVIDOR + 1
NOW = datetime(2026, 1, 2, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("EMPIREMUSE_HOME", str(tmp_path / "runtime"))


@pytest.fixture
def pool():
    return SimpleNamespace(user_locks=UserLocks())


async def no_pause(_seconds):
    pass


async def run_pass(pool):
    return dict(await seal_pass.seal_files(pool, sleep=no_pause))


async def save_queue(user_id=MEMBER, title="Canção"):
    await saved_queue.store_saved_queue(user_id, [faixa_info(0, title=title)], SERVIDOR, NOW)


async def titles(user_id=MEMBER):
    return [track["title"] for track in (await saved_queue.load_saved_queue(user_id, SERVIDOR))["tracks"]]


def save_session(guild_id=SERVIDOR, **changes):
    session_store.encode_for_disk(BOT_ID, guild_id, sessao_minima(_id=guild_id, **changes))


def session_path(guild_id=SERVIDOR, suffix=""):
    return session_store.sessions_dir(BOT_ID) / f"{guild_id}.json{suffix}"


def stored():
    """Nome -> bytes de tudo o que está nas duas pastas."""
    folders = (saved_queue.queues_dir(), session_store.sessions_dir(BOT_ID))
    return {path.name: path.read_bytes() for folder in folders if folder.is_dir() for path in folder.iterdir()}


async def seed(key, old=None):
    use_key(key, old)
    await save_queue()
    await save_queue(OTHER)
    save_session()


# ============================================================================ ameaças


@pytest.mark.parametrize("key", [None, KEY], ids=["sem-chave", "chave-errada"])
async def test_a_wrong_or_missing_key_keeps_every_file_as_it_is(pool, key):
    await seed(LOST_KEY)
    before = stored()

    use_key(key)
    with pytest.raises(GenericError, match="incompatível"):
        await titles()
    assert session_store.read_local_sessions(BOT_ID) == []
    if key is not None:
        assert await run_pass(pool) == {"unreadable:unknown_key": 4}
    assert stored() == before

    use_key(LOST_KEY)  # a chave certa volta: nada se perdeu
    assert await titles() == ["Canção"] and len(session_store.read_local_sessions(BOT_ID)) == 1


async def test_a_crash_in_the_middle_of_the_pass_loses_nothing_and_the_next_start_finishes(pool, monkeypatch):
    await seed(None)
    before, real, calls = stored(), os.replace, []

    class Crash(BaseException):
        """A queda do processo: nem a limpeza do temporário roda."""

    use_key(KEY)
    with monkeypatch.context() as patch, pytest.raises(Crash):

        def crash(source, target):
            calls.append(target)
            if len(calls) == 2:
                patch.setattr(os, "unlink", lambda *_: None)
                raise Crash
            real(source, target)

        patch.setattr(os, "replace", crash)
        for folder in await seal_pass._folders(pool):  # sem a thread, que não repassa uma queda
            for owner, names in seal_pass._pending(folder).items():
                seal_pass._seal_files(folder, owner, names)
    left = stored()
    assert sum(name.endswith(".tmp") for name in left) == 1
    assert sum(left[name] == before[name] for name in before) == 3  # só um foi trocado; os outros seguem inteiros

    assert await run_pass(pool) == {"sealed": 3, "orphans": 1}
    assert sorted(stored()) == sorted(before) and await titles() == await titles(OTHER) == ["Canção"]


async def test_only_sealed_bytes_reach_the_disk_temporary_files_included(pool, monkeypatch):
    await seed(None)
    use_key(KEY)
    written, real = [], os.replace

    def spy(source, target):
        with open(source, "rb") as file:
            written.append(file.read())
        real(source, target)

    monkeypatch.setattr(os, "replace", spy)
    await run_pass(pool)
    await save_queue()
    save_session()
    session_store.mark_local_session(BOT_ID, SERVIDOR, lambda data: True)

    assert len(written) == 4 + 1 + 2 + 2
    assert all(raw.startswith(b"enc:v1:") and b"tracks" not in raw and b"queue" not in raw for raw in written)


@pytest.mark.parametrize("erase", ["person", "server", "hardreset"])
async def test_the_pass_never_brings_back_a_file_erased_while_it_runs(pool, erase, monkeypatch):
    """O apagamento chega com a passada no meio da regravação: espera a vez e o arquivo não volta."""
    await seed(None)
    use_key(KEY)
    loop, inside, go_on = asyncio.get_running_loop(), asyncio.Event(), asyncio.Event()
    paused = saved_queue.saved_queue_path(MEMBER) if erase == "person" else session_path()
    real = sealed_files.write_stored

    def slow_write(path, raw, aad):
        if path == paused:
            loop.call_soon_threadsafe(inside.set)
            asyncio.run_coroutine_threadsafe(go_on.wait(), loop).result(10)
        real(path, raw, aad)

    async def remove():
        if erase == "person":
            async with pool.user_locks.lock(MEMBER):
                saved_queue.delete_saved_queues(MEMBER)
        elif erase == "server":
            async with player_resume.session_lock(pool, BOT_ID, SERVIDOR):
                session_store.delete_local_session(BOT_ID, SERVIDOR)
        else:
            await hardreset._remove_session_files(pool, [str(BOT_ID)])

    monkeypatch.setattr(sealed_files, "write_stored", slow_write)
    sealing = asyncio.create_task(run_pass(pool))
    await asyncio.wait_for(inside.wait(), 10)
    erasing = asyncio.create_task(remove())
    await asyncio.sleep(0)
    assert not erasing.done()
    go_on.set()
    await asyncio.gather(sealing, erasing)

    left = {f"{MEMBER}.json"} if erase == "person" else {f"{SERVIDOR}.json", f"{SERVIDOR}.json.bak"}
    assert not left & set(stored()) and f"{OTHER}.json" in stored()


async def test_a_file_erased_after_the_listing_is_skipped(pool):
    await seed(None)
    use_key(KEY)
    queues, _sessions = await seal_pass._folders(pool)
    pending = seal_pass._pending(queues)
    saved_queue.delete_saved_queues(MEMBER)

    assert seal_pass._seal_files(queues, MEMBER, pending[MEMBER]) == {}
    assert f"{MEMBER}.json" not in stored()


async def test_a_file_copied_to_another_owner_does_not_open():
    await seed(KEY)
    saved_queue.saved_queue_path(7).write_bytes(saved_queue.saved_queue_path(MEMBER).read_bytes())
    session_path(GUILD_2).write_bytes(session_path().read_bytes())

    with pytest.raises(GenericError, match="incompatível"):
        await titles(7)
    assert [data["_id"] for data in session_store.read_local_sessions(BOT_ID)] == [SERVIDOR]
    assert session_at(session_path(suffix=".bak"), BOT_ID, SERVIDOR)["_id"] == SERVIDOR  # a cópia tem o mesmo dono
    assert saved_queue.queue_aad(MEMBER) == associated_data("saved_queue", MEMBER, "file")
    assert session_store.session_aad(BOT_ID, SERVIDOR) == associated_data("session", BOT_ID, str(SERVIDOR))


# ============================================================================ a) um arquivo não para os outros


async def test_one_file_that_does_not_open_never_stops_the_others(pool, caplog):
    use_key(KEY)
    for guild_id in (SERVIDOR, GUILD_2, GUILD_2 + 1, GUILD_2 + 2):
        save_session(guild_id)
    sealed = session_path(GUILD_2).read_bytes()
    session_path().write_bytes(sealed[:-8] + b"AAAAAAA=")  # adulterado
    session_path(GUILD_2 + 1).write_bytes(b"enc:v9:abc")  # versão desconhecida

    with caplog.at_level(logging.WARNING):
        read = session_store.read_local_sessions(BOT_ID)

    assert [data["_id"] for data in read] == [GUILD_2, GUILD_2 + 2]
    reasons = [record.getMessage().rpartition(" ")[2] for record in caplog.records]
    assert reasons == ["tampered", "malformed"]
    assert session_path().is_file() and session_path(GUILD_2 + 1).is_file()


# ============================================================================ b) o apagamento de uma pessoa


@pytest.mark.parametrize("damage", ["unknown_key", "too_big"])
async def test_an_erasure_with_a_session_that_does_not_open_is_partial_and_the_next_start_finishes(
    tmp_path, monkeypatch, damage
):
    use_key(LOST_KEY)
    mundo = Mundo("file", monkeypatch, tmp_path)
    await mundo.gravar(sessao())
    original = session_path().read_bytes()
    if damage == "too_big":
        with open(session_path(), "ab") as file:
            file.truncate(sealed_files.sealed_limit(session_store.MAX_BYTES) + 1)
    unopened = session_path().read_bytes()
    use_key(KEY, LOST_KEY if damage == "too_big" else None)
    await mundo.gravar(sessao(GUILD_2))

    report = await mundo.apagar()

    assert report.status is ErasureStatus.PARTIAL and report.failed == ("player_sessions",)
    assert session_path().read_bytes() == unopened  # nem apagado, nem regravado
    for suffix in ("", ".bak"):
        assert marcadas(session_at(session_path(GUILD_2, suffix), BOT_ID, GUILD_2)) == ESPERADO
    if damage == "too_big":  # a cópia abre e é marcada mesmo com o JSON ilegível
        assert marcadas(session_at(session_path(suffix=".bak"), BOT_ID, SERVIDOR)) == ESPERADO

    session_path().write_bytes(original)
    use_key(KEY, LOST_KEY)
    await mundo.mundo.service.resume_pending()

    assert marcadas(session_at(session_path(), BOT_ID, SERVIDOR)) == ESPERADO
    assert await mundo.mundo.service.pending.read(ALVO) is None


# ============================================================================ c) as vezes


async def test_saving_a_queue_waits_for_the_turn_of_the_member():
    from tests.support.formato_fila_salva import Music, montar_cenario, tres_faixas

    use_key(KEY)
    cog, inter = montar_cenario(None, tres_faixas())
    path = saved_queue.saved_queue_path(inter.author.id)
    async with cog.bot.pool.user_locks.lock(inter.author.id):
        saving = asyncio.create_task(Music.save_queue.callback(cog, inter))
        await asyncio.sleep(0.05)
        assert not path.exists()
    await saving
    assert path.read_bytes().startswith(b"enc:v1:")


async def test_a_cancelled_write_keeps_the_turn_until_it_ends(pool):
    loop, inside, go_on, done = asyncio.get_running_loop(), asyncio.Event(), asyncio.Event(), []

    def write():
        loop.call_soon_threadsafe(inside.set)
        asyncio.run_coroutine_threadsafe(go_on.wait(), loop).result(10)
        done.append(True)

    async def in_turn():
        async with pool.user_locks.lock(MEMBER):
            await sealed_files.finish_in_thread(write)

    task = asyncio.create_task(in_turn())
    await asyncio.wait_for(inside.wait(), 10)
    task.cancel()
    await asyncio.sleep(0)
    assert pool.user_locks.lock(MEMBER).locked() and not done
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert done


# ============================================================================ d) texto puro nunca por cima de um arquivo cifrado


async def test_without_the_key_a_save_never_replaces_a_sealed_file(caplog):
    await seed(KEY)
    before = stored()
    use_key(None)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(GenericError, match="(?i)não foi possível"):
            await save_queue(title="Outra")
        assert await cog_de_sessoes().save_session_local(SERVIDOR, sessao_minima(volume=7)) is False
    assert stored() == before
    assert sum("SealedFileKept" in record.getMessage() for record in caplog.records) == 2

    session_path().unlink()  # só a cópia é cifrada: o JSON novo sai e a cópia fica
    save_session()
    assert session_path().read_bytes().startswith(b"{")
    assert session_path(suffix=".bak").read_bytes() == before[f"{SERVIDOR}.json.bak"]


async def test_with_the_key_a_normal_save_replaces_a_file_it_cannot_open():
    await seed(LOST_KEY)
    use_key(KEY)

    await save_queue(title="Nova")
    save_session(volume=7)

    assert await titles() == ["Nova"]
    assert session_store.read_local_sessions(BOT_ID)[0]["volume"] == 7


# ============================================================================ e) tetos


async def test_the_caps_hold_for_the_plain_and_for_the_sealed_size(tmp_path):
    path, aad, cap = tmp_path / "x.json", b"aad", 1000
    use_key(KEY)
    sealed_files.write_stored(path, b"a" * cap, aad)
    assert path.stat().st_size == sealed_files.sealed_limit(cap) == 16 + 4 * ((cap + 28 + 2) // 3)
    assert sealed_files.read_stored(path, cap, aad) == b"a" * cap

    with open(path, "ab") as file:
        file.write(b"\n")
    with pytest.raises(DecryptFailed, match="too_big"):
        sealed_files.read_stored(path, cap, aad)
    for size in (cap + 1, sealed_files.sealed_limit(cap) + 1):  # o texto puro não ganha o teto do cifrado
        path.write_bytes(b"a" * size)
        with pytest.raises(SchemaError) as error:
            sealed_files.read_stored(path, cap, aad)
        assert error.value.code == "too_big"


# ============================================================================ f) a passada


async def test_the_pass_seals_reseals_counts_and_cleans_only_its_two_folders(pool, caplog):
    await seed(None)
    use_key(OLD_KEY)
    save_session(GUILD_2)
    session_path(GUILD_2, ".bak").unlink()
    use_key(LOST_KEY)
    await save_queue(OTHER)
    saved_queue.saved_queue_path(7).write_bytes(b"\xff\xfe")  # nem UTF-8: fica como está
    queues = saved_queue.queues_dir()
    orphans = [queues / f"{MEMBER}.json.abc_1234.tmp", session_path(suffix=".bak.abcd1234.tmp")]
    kept = [
        queues / "notas.json.abcd1234.tmp",
        queues / f"{MEMBER}.json.bak",
        queues.parent / f"{MEMBER}.json.abcd1234.tmp",
        session_store.sessions_root() / f"{SERVIDOR}.json.abcd1234.tmp",
        queues / "007.json",
    ]
    for path in orphans + kept:
        path.write_bytes(b"{}")
    (queues / "8.json").symlink_to(kept[0])

    use_key(KEY, OLD_KEY)
    with caplog.at_level(logging.INFO):
        await seal_pass.run_seal_pass(pool)

    (line,) = [record for record in caplog.records if record.name == seal_pass.__name__]
    assert line.levelno == logging.WARNING
    assert line.getMessage() == (
        "Filas salvas e sessões no disco: 3 cifrado(s), 1 recifrado(s) com a chave atual, 2 ilegível(is) (encoding: 1, unknown_key: 1), "
        "0 com falha de leitura ou gravação, 2 temporário(s) removido(s)."
    )
    assert not any(path.exists() for path in orphans) and all(path.read_bytes() == b"{}" for path in kept)
    assert sealed_files.is_current(session_path(suffix=".bak"))  # a cópia, por si

    saved_queue.saved_queue_path(7).unlink()
    saved_queue.delete_saved_queues(OTHER)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        await seal_pass.run_seal_pass(pool)
    (line,) = [record for record in caplog.records if record.name == seal_pass.__name__]
    assert line.levelno == logging.INFO and ": 0 cifrado(s), 0 recifrado(s)" in line.getMessage()
    use_key(KEY)  # zero recifrados e zero ilegíveis: a chave antiga sai e tudo abre
    assert await titles() == ["Canção"] and len(session_store.read_local_sessions(BOT_ID)) == 2


async def test_the_pass_goes_on_after_a_disk_failure_and_pauses_between_owners(pool, monkeypatch):
    await seed(None)
    use_key(KEY)
    real, pauses = sealed_files.write_private_atomic, []

    def full_disk(path, data):
        if path.name == f"{MEMBER}.json":
            raise OSError("disco cheio")
        real(path, data)

    async def pause(seconds):
        pauses.append(seconds)

    monkeypatch.setattr(sealed_files, "write_private_atomic", full_disk)
    totals = await seal_pass.seal_files(pool, sleep=pause)

    assert totals == {"sealed": 3, "failed": 1} and pauses == [seal_pass.PAUSE_S] * 3
    assert stored()[f"{MEMBER}.json"].startswith(b"{")

    monkeypatch.setattr(seal_pass, "_pending", lambda folder: real(None, None))
    await seal_pass.run_seal_pass(pool)  # um erro inesperado nunca sobe


async def test_a_folder_that_cannot_be_listed_or_a_file_that_cannot_be_read_is_counted(pool, monkeypatch):
    await seed(None)
    use_key(KEY)

    def denied(path):
        raise PermissionError("negado")

    with monkeypatch.context() as patch:
        patch.setattr(seal_pass, "is_current", denied)
        assert await run_pass(pool) == {"failed": 4}
    monkeypatch.setattr(os, "scandir", denied)
    monkeypatch.setattr(session_store, "stored_bot_ids", lambda: [])
    assert await run_pass(pool) == {"failed": 1}
