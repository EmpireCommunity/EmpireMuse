"""S-59: o apagamento marca as faixas da pessoa nas sessões do player gravadas (JSON, ``.bak`` e cópia no MongoDB), sob a vez da sessão.

Uma sessão que a subida não retomou (servidor indisponível, canal sem permissão) fica gravada; a próxima subida é outro processo, sem
sepultura nem conjunto da subida, e só a marca gravada impede que as faixas voltem ligadas à pessoa.
"""

import asyncio
import copy
import importlib.util
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock
from weakref import WeakValueDictionary

import pytest

from empiremuse.cogs import player_resume
from empiremuse.rules.erasure import ErasureStatus
from empiremuse.serialization import session as session_codec
from empiremuse.serialization.files import write_private_atomic
from empiremuse.utils import erasure, sealed_files
from empiremuse.utils.client import BotPool
from empiremuse.utils.music import session_store
from empiremuse.utils.music.models.next_song import FORGOTTEN
from tests.support.erasure_world import ALVO, montar_mundo
from tests.support.formatos_reais import BOT_ID, SERVIDOR, MongoEmMemoria, cog_de_sessoes, faixa_youtube
from tests.support.sealed import session_at
from tests.support.sessoes import sessao_minima

pytestmark = [pytest.mark.asyncio, pytest.mark.critical, pytest.mark.regression, pytest.mark.usefixtures("disk_key")]

OUTRO = 1100000000000000099
OUTRO_SERVIDOR = 1100000000000000077
KEY = "player_sessions"


def info(n: int, requester: int) -> dict:
    faixa = faixa_youtube(n, requester=requester)
    dados = copy.deepcopy(faixa.info)
    dados["id"] = faixa.id
    return dados


def sessao(guild_id: int = SERVIDOR, *, extra_queue=()) -> dict:
    return sessao_minima(
        _id=guild_id,
        queue=[info(0, ALVO), info(1, OUTRO), *extra_queue],
        played=[info(2, ALVO)],
        queue_autoplay=[info(3, OUTRO)],
        failed_tracks=[info(4, ALVO)],
    )


def sem_marcas(dados: dict) -> dict:
    limpo = copy.deepcopy(dados)
    for chave in player_resume.SESSION_TRACK_LISTS:
        for faixa in limpo[chave]:
            faixa["extra"].pop(FORGOTTEN, None)
    return limpo


def marcadas(dados: dict) -> dict[int, bool]:
    """Número da faixa -> marcada, em todas as listas que a retomada lê."""
    return {
        int(faixa["identifier"][2:]): bool(faixa["extra"].get(FORGOTTEN))
        for chave in player_resume.SESSION_TRACK_LISTS
        for faixa in dados[chave]
    }


ESPERADO = {0: True, 1: False, 2: True, 3: False, 4: True}


class Mundo:
    def __init__(self, kind, monkeypatch, tmp_path):
        monkeypatch.setenv("EMPIREMUSE_HOME", str(tmp_path / "runtime"))
        self.mongo = MongoEmMemoria() if kind == "mongo" else None
        self.cog = cog_de_sessoes(mongo=self.mongo)
        self.mundo = montar_mundo(tmp_path, passada2_livre=True)
        self.mundo.pool.get_all_bots = lambda: [self.cog.bot]

    async def gravar(self, dados: dict) -> None:
        # cópia local: lida na subida (e migrada) também com MongoDB
        await self.cog.save_session_local(dados["_id"], dados)
        if self.mongo is not None:
            await self.cog.save_session_mongo(dados["_id"], dados)

    async def lidas(self) -> list[dict]:
        """Todas as cópias guardadas que a retomada (ou a migração da subida) lê, mais a ``.bak``."""
        copias = list(session_store.read_local_sessions(BOT_ID))
        if self.mongo is not None:
            copias += await session_store.read_mongo_sessions(self.mongo, str(BOT_ID))
        for guild_id in sorted({dados["_id"] for dados in copias}):
            bak = session_store.sessions_dir(BOT_ID) / f"{guild_id}.json.bak"
            copias.append(session_at(bak, BOT_ID, guild_id))
        return copias

    async def apagar(self):
        return await self.mundo.service.erase_user(ALVO, source="slash")


@pytest.fixture(params=["file", "mongo"])
def kind(request):
    return request.param


async def test_a_stored_session_not_resumed_comes_back_marked_after_the_erasure(kind, monkeypatch, tmp_path):
    mundo = Mundo(kind, monkeypatch, tmp_path)
    vizinho = sessao_minima(_id=OUTRO_SERVIDOR, queue=[info(5, OUTRO)])
    await mundo.gravar(sessao())
    await mundo.gravar(vizinho)
    arquivo_vizinho = session_store.sessions_dir(BOT_ID) / f"{OUTRO_SERVIDOR}.json"
    antes_vizinho = arquivo_vizinho.read_bytes()
    referencia = sem_marcas(next(d for d in session_store.read_local_sessions(BOT_ID) if d["_id"] == SERVIDOR))

    relatorio = await mundo.apagar()

    copias = [dados for dados in await mundo.lidas() if dados["_id"] == SERVIDOR]
    assert relatorio.status is ErasureStatus.OK
    assert relatorio.counts[KEY] == len(copias) == (3 if kind == "mongo" else 2)
    for dados in copias:
        assert marcadas(dados) == ESPERADO  # só as faixas dela; as dos outros seguem como estavam
        assert sem_marcas(dados) == referencia  # o resto da sessão não muda
    assert arquivo_vizinho.read_bytes() == antes_vizinho  # sessão sem faixas dela não é regravada
    # a próxima subida (processo novo, sem sepultura) monta as faixas com a marca
    faixas, _ = BotPool.process_track_cls(None, copias[0]["queue"] + copias[0]["played"])
    assert [bool(faixa.info["extra"].get(FORGOTTEN)) for faixa in faixas] == [True, False, True]


async def test_a_save_in_progress_finishes_first_and_loses_nothing(kind, monkeypatch, tmp_path):
    mundo = Mundo(kind, monkeypatch, tmp_path)
    await mundo.gravar(sessao())

    pool = mundo.cog.bot.pool  # o mesmo pool do apagamento: as vezes moram nele
    mundo.mundo.pool.session_locks = pool.session_locks = WeakValueDictionary()
    async with player_resume.session_lock(pool, BOT_ID, SERVIDOR):  # uma gravação na vez da sessão
        vez = player_resume.session_lock(pool, BOT_ID, SERVIDOR)
        chegou, espera = asyncio.Event(), vez.acquire

        async def avisa_e_espera():
            chegou.set()
            return await espera()

        monkeypatch.setattr(vez, "acquire", avisa_e_espera)
        apagamento = asyncio.create_task(mundo.apagar())
        await asyncio.wait_for(chegou.wait(), 5)  # o apagamento chegou à vez e espera a gravação
        assert not apagamento.done()
        await mundo.gravar(sessao(extra_queue=[info(6, OUTRO), info(7, ALVO)]))
    relatorio = await apagamento

    assert relatorio.status is ErasureStatus.OK
    for dados in await mundo.lidas():
        assert marcadas(dados) == {**ESPERADO, 6: False, 7: True}


async def test_a_write_failure_is_reported_and_the_session_stays_whole(kind, monkeypatch, tmp_path):
    mundo = Mundo(kind, monkeypatch, tmp_path)
    await mundo.gravar(sessao())
    antes = await mundo.lidas()

    def falha(*_args, **_kwargs):
        raise OSError("disco cheio")

    async def falha_mongo(**_kwargs):
        raise OSError("sem conexão")

    monkeypatch.setattr(sealed_files, "write_private_atomic", falha)
    if mundo.mongo is not None:
        mundo.mongo.update_data = falha_mongo

    relatorio = await mundo.apagar()

    assert relatorio.status is ErasureStatus.PARTIAL and KEY in relatorio.failed
    assert await mundo.lidas() == antes  # nada pela metade: a sessão segue legível e inteira


# ============================================================================ S-62, S-63 e S-64

OUTRO_BOT = 1100000000000000055  # um bot que não está no pool (falhou ao subir ou saiu da configuração)


async def test_the_boot_migration_writes_the_erasure_mark_of_a_session_read_before_it(monkeypatch, tmp_path):
    """S-62: a migração da subida leu a sessão; o apagamento acontece antes de ela gravar; a cópia migrada sai marcada."""
    mundo = Mundo("mongo", monkeypatch, tmp_path)
    await mundo.cog.save_session_local(SERVIDOR, sessao())  # sobra no disco: a subida migra para o MongoDB
    bot = mundo.cog.bot
    bot.pool.erasure_tombstones = mundo.mundo.pool.erasure_tombstones
    bot.pool.get_all_bots = lambda: [bot]
    bot.player_resuming, bot.bot_ready, bot.players_resumed = False, True, {}
    bot.wait_until_ready = AsyncMock()
    bot.loop = asyncio.get_running_loop()
    mundo.cog.resume_player = AsyncMock()
    mundo.cog._radio_owns_session = AsyncMock(return_value=(False, False))
    lida, seguir = asyncio.Event(), asyncio.Event()
    ler_disco = mundo.cog.get_player_sessions_local

    async def ler_e_parar():
        sessoes = await ler_disco()
        lida.set()
        await seguir.wait()
        return sessoes

    mundo.cog.get_player_sessions_local = ler_e_parar
    subida = asyncio.create_task(mundo.cog.resume_players())
    await lida.wait()

    relatorio = await mundo.apagar()
    seguir.set()
    await subida

    migradas = await session_store.read_mongo_sessions(mundo.mongo, str(BOT_ID))
    assert relatorio.status is ErasureStatus.OK
    assert [marcadas(dados) for dados in migradas] == [ESPERADO]
    assert not session_store.sessions_dir(BOT_ID).joinpath(f"{SERVIDOR}.json").exists()  # a origem saiu depois da cópia


@pytest.mark.parametrize("store", ["file", "mongo"])
async def test_a_stored_session_of_a_bot_outside_the_pool_is_marked_or_reported(store, monkeypatch, tmp_path):
    """S-63: o arquivo de um bot fora do pool é marcado; no MongoDB, sem banco conhecido, o passo fica parcial enquanto houver bot falho."""
    mundo = Mundo("file", monkeypatch, tmp_path)
    session_store.encode_for_disk(OUTRO_BOT, SERVIDOR, sessao())
    if store == "mongo":
        mundo.mundo.pool.failed_bots = {"BOT_2": "falhou ao subir"}
        mundo.mundo.pool.config = {"MONGO": "mongodb://configurado"}

    relatorio = await mundo.apagar()

    pasta = session_store.sessions_dir(OUTRO_BOT)
    for nome in (f"{SERVIDOR}.json", f"{SERVIDOR}.json.bak"):
        assert marcadas(session_at(pasta / nome, OUTRO_BOT, SERVIDOR)) == ESPERADO
    if store == "mongo":
        assert relatorio.status is ErasureStatus.PARTIAL and KEY in relatorio.failed
    else:
        assert relatorio.status is ErasureStatus.OK and relatorio.counts[KEY] == 2


async def test_a_cancelled_migration_keeps_its_turn_until_the_write_ends(monkeypatch, tmp_path):
    """O cog descarregado cancela a subida, mas a escrita segue na thread: a vez só passa quando ela termina."""
    mundo = Mundo("file", monkeypatch, tmp_path)
    gravando, pode_terminar, apagou = asyncio.Event(), asyncio.Event(), []

    async def save(_guild_id, _dados):
        gravando.set()
        await pode_terminar.wait()
        return True

    async def delete(guild_id):
        apagou.append(guild_id)

    subida = asyncio.create_task(mundo.cog._migrate(sessao(), save, delete))
    await asyncio.wait_for(gravando.wait(), 5)
    subida.cancel()
    with pytest.raises(asyncio.CancelledError):
        await subida

    vez = player_resume.session_lock(mundo.cog.bot.pool, BOT_ID, SERVIDOR)
    assert vez.locked()
    pode_terminar.set()
    async with asyncio.timeout(5), vez:
        assert apagou == [SERVIDOR]


async def test_a_bak_that_alone_holds_the_tracks_is_marked(monkeypatch, tmp_path):
    """S-64: o JSON novo não tem faixas dela, a ``.bak`` (mais velha) tem: a ``.bak`` sai marcada."""
    mundo = Mundo("file", monkeypatch, tmp_path)
    await mundo.gravar(sessao())
    pasta = session_store.sessions_dir(BOT_ID)
    sem_ela = sessao_minima(_id=SERVIDOR, queue=[info(5, OUTRO)])
    write_private_atomic(pasta / f"{SERVIDOR}.json", session_codec.encode_session(sem_ela))

    relatorio = await mundo.apagar()

    bak = session_at(pasta / f"{SERVIDOR}.json.bak", BOT_ID, SERVIDOR)
    assert relatorio.status is ErasureStatus.OK and relatorio.counts[KEY] == 1
    assert marcadas(bak) == ESPERADO


# ============================================================================ S-60, S-65, S-66 e as vezes no pool


async def test_an_erasure_while_the_migration_writes_marks_the_copy_before_the_source_goes(monkeypatch, tmp_path):
    """S-65: o apagamento chega enquanto a migração grava; a cópia gravada sai marcada antes de a origem ser apagada."""
    mundo = Mundo("file", monkeypatch, tmp_path)
    apagadas = []

    async def save(guild_id, dados):
        gravada = await mundo.cog.save_session_local(guild_id, dados)
        mundo.cog.bot.pool.erasure_tombstones.mark(ALVO)
        return gravada

    async def delete(guild_id):
        apagadas.append([marcadas(dados) for dados in session_store.read_local_sessions(BOT_ID)])

    await mundo.cog._migrate(sessao(), save, delete)

    assert apagadas == [[ESPERADO]]


def _bot(*, ready=True, cog=True, resumed=False):
    return SimpleNamespace(bot_ready=ready, player_resumed=resumed, get_cog=lambda name: object() if cog else None)


def _pool_de_subida(*bots):
    relogio = SimpleNamespace(agora=0.0)
    sepulturas = erasure.ErasureTombstones(clock=lambda: relogio.agora)
    sepulturas.mark(ALVO)
    return SimpleNamespace(erasure_tombstones=sepulturas, get_all_bots=lambda: list(bots)), relogio


async def test_a_ready_bot_without_the_session_cog_does_not_hold_the_boot_set():
    """S-60: sem o cog de sessões ninguém marca ``player_resumed``."""
    pool, _ = _pool_de_subida(_bot(resumed=True), _bot(cog=False))

    erasure.settle_boot_erasures(pool)

    assert pool.erasure_tombstones.boot_erased == frozenset()


async def test_a_bot_never_ready_holds_the_boot_set_only_until_the_deadline():
    pool, relogio = _pool_de_subida(_bot(ready=False))
    erasure.settle_boot_erasures(pool)
    assert pool.erasure_tombstones.boot_erased == {ALVO}

    relogio.agora = erasure.BOOT_HOLD_MAX_S
    pool.erasure_tombstones.resume_started()
    erasure.settle_boot_erasures(pool)
    assert pool.erasure_tombstones.boot_erased == {ALVO}  # com retomada pendente, nunca

    pool.erasure_tombstones.resume_ended()
    erasure.settle_boot_erasures(pool)
    assert pool.erasure_tombstones.boot_erased == frozenset()


async def test_a_bot_still_resuming_holds_the_boot_set_past_the_deadline():
    pool, relogio = _pool_de_subida(_bot())
    relogio.agora = erasure.BOOT_HOLD_MAX_S * 2

    erasure.settle_boot_erasures(pool)

    assert pool.erasure_tombstones.boot_erased == {ALVO}


async def test_an_erasure_after_the_boot_of_a_bot_without_the_cog_holds_nothing(monkeypatch, tmp_path):
    mundo = Mundo("file", monkeypatch, tmp_path)
    mundo.mundo.pool.get_all_bots = lambda: [mundo.cog.bot]
    mundo.cog.bot.bot_ready, mundo.cog.bot.get_cog = True, lambda name: None

    await mundo.apagar()

    assert mundo.mundo.pool.erasure_tombstones.boot_erased == frozenset()


async def test_a_shielded_write_that_fails_with_nobody_waiting_is_logged(monkeypatch, tmp_path, caplog):
    """S-66: quem esperava desistiu; só o tipo da falha e o servidor vão ao log."""
    mundo = Mundo("file", monkeypatch, tmp_path)
    gravando, falhe = asyncio.Event(), asyncio.Event()

    async def save(_guild_id, _dados):
        gravando.set()
        await falhe.wait()
        raise OSError("conteudo-secreto")

    subida = asyncio.create_task(mundo.cog._migrate(sessao(), save, None))
    await asyncio.wait_for(gravando.wait(), 5)
    subida.cancel()
    with pytest.raises(asyncio.CancelledError):
        await subida

    with caplog.at_level(logging.WARNING):
        falhe.set()
        async with asyncio.timeout(5), player_resume.session_lock(mundo.cog.bot.pool, BOT_ID, SERVIDOR):
            await asyncio.sleep(0)

    avisos = [r for r in caplog.records if r.name == "empiremuse.player"]
    assert len(avisos) == 1 and "OSError" in avisos[0].getMessage()
    assert "conteudo-secreto" not in caplog.text


async def test_the_session_turn_survives_a_cog_reload():
    """A recarga do cog executa o módulo de novo; a vez de uma gravação antiga continua valendo para as novas."""
    spec = importlib.util.spec_from_file_location("player_resume_recarregado", player_resume.__file__)
    recarregado = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(recarregado)
    pool = SimpleNamespace()

    antiga = player_resume.session_lock(pool, BOT_ID, SERVIDOR)

    assert recarregado.session_lock(pool, BOT_ID, SERVIDOR) is antiga
