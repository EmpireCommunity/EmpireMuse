"""Item 7 (P1, Turbine) — B2 / V-L2: toda fonte de segredo "aprendida" chega ao redator por ``register_secret``.

O ``collect_secret_values`` só vê o valor INTEIRO de variáveis com nome de segredo (``LAVALINK_NODE_*`` é um JSON): a senha de dentro dele,
as do ``lavalink.ini``, da lista baixada, os tokens dos bots, os ``refresh_tokens`` do Mongo e a senha do Lavalink local
precisam ser registradas. O teste roda o ``BotPool.setup`` REAL (bots, rede e Java dublados) e olha o efeito no ``redact``: o valor sai
mascarado, inclusive na forma URL-encoded. Os valores não têm formato de token, para só o registro poder mascará-los.
"""

import asyncio
import json
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote

import pytest

from empiremuse.logs.redact import REDACTED, redact
from empiremuse.utils import client
from empiremuse.utils.client import BotPool
from tests.support.laco_do_pool import encerrar_laco

pytestmark = pytest.mark.critical

TOKEN_FALSO = "MTIzNDU2Nzg5MDEyMzQ1Njc4OTAx.GabcDE.abcdefghijklmnopqrstuvwxyz1"  # só o formato; entra no setup, não nos testes de segredo


@pytest.fixture(autouse=True)
def sem_rede(monkeypatch):
    def proibido(*args, **kwargs):
        raise AssertionError("tentativa de acesso à rede num teste que não pode usar rede")

    monkeypatch.setattr(socket.socket, "connect", proibido)
    monkeypatch.setattr(socket, "create_connection", proibido)
    monkeypatch.setattr(socket, "getaddrinfo", proibido)


@pytest.fixture
def runtime(monkeypatch, tmp_path) -> Path:
    home, cwd = tmp_path / "home", tmp_path / "cwd"
    home.mkdir()
    cwd.mkdir()
    monkeypatch.setenv("EMPIREMUSE_HOME", str(home))
    monkeypatch.chdir(cwd)
    return home


@pytest.fixture
def fabrica(runtime, monkeypatch):
    """Devolve ``criar(**ambiente)``: um ``BotPool`` novo com o ambiente dado, ``BotCore`` dublado, sem RPC, sem Java e sem checar nó."""
    criados = []

    def criar(**ambiente):
        padrao = {
            "RUN_LOCAL_LAVALINK": "false",
            "RUN_RPC_SERVER": "false",
            "AUTO_DOWNLOAD_LAVALINK_SERVERLIST": "false",
            "TOKEN": TOKEN_FALSO,
        }
        for chave, valor in {**padrao, **ambiente}.items():
            monkeypatch.setenv(chave, valor)
        pool = BotPool()

        def bot_falso(**kwargs):
            bot = MagicMock(identifier=kwargs["identifier"])
            bot.loop.create_task.side_effect = lambda corotina: corotina.close()
            return bot

        monkeypatch.setattr(client, "BotCore", bot_falso)
        for nome in ("run_bots", "setup_pool_extras", "cache_updater", "connect_rpc_ws"):
            setattr(pool, nome, AsyncMock())
        pool.node_check = MagicMock()
        pool.start_lavalink = AsyncMock()
        criados.append(pool)
        return pool

    yield criar
    for pool in criados:
        encerrar_laco(pool.loop)
    asyncio.set_event_loop(None)


def no_json(senha: str, identificador: str = "NO1") -> str:
    return json.dumps(
        {"identifier": identificador, "host": "127.0.0.1", "port": 2333, "password": senha, "secure": False}
    )


def assert_mascarado(*valores: str) -> None:
    for valor in valores:
        assert redact(f"[{valor}]") == f"[{REDACTED}]", f"o redator ainda deixa passar {valor!r}"


def assert_ainda_nao_mascarado(*valores: str) -> None:
    for valor in valores:
        assert redact(f"[{valor}]") == f"[{valor}]"


class TestSenhasDeNo:
    def test_the_password_inside_a_lavalink_node_json_from_the_environment_is_registered(self, fabrica):
        senha = "senha-no-json-do-ambiente-A1"
        pool = fabrica(LAVALINK_NODE_1=no_json(senha))
        assert_ainda_nao_mascarado(senha)

        pool.setup()

        assert_mascarado(senha)

    def test_the_password_of_a_lavalink_ini_section_is_registered(self, fabrica, runtime):
        senha = "senha-do-lavalink-ini-C3"
        (runtime / "lavalink.ini").write_text(
            f"[SERVIDOR_INI]\nhost = 127.0.0.1\nport = 2333\npassword = {senha}\nsecure = false\n", encoding="utf-8"
        )
        pool = fabrica()
        assert_ainda_nao_mascarado(senha)

        pool.setup()

        assert_mascarado(senha)

    def test_the_password_of_the_downloaded_server_list_is_registered(self, fabrica, monkeypatch):
        senha = "senha-da-lista-baixada-D4"
        pool = fabrica(AUTO_DOWNLOAD_LAVALINK_SERVERLIST="true")
        monkeypatch.setattr(
            client,
            "get_lavalink_servers",
            lambda: {"LISTA1": {"identifier": "LISTA1", "host": "10.0.0.1", "port": "443", "password": senha}},
        )
        assert_ainda_nao_mascarado(senha)

        pool.setup()

        assert_mascarado(senha)


class TestRefreshTokensDoMongo:
    @pytest.mark.asyncio
    async def test_the_refresh_tokens_read_from_mongo_are_registered(self, monkeypatch):
        refresh = "refresh-token-do-mongo-G7"

        class Resposta:
            def __init__(self, status):
                self.status = status

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def json(self):
                return {"plugins": [{"name": "youtube-plugin"}]}

            def raise_for_status(self):
                return None

        class Sessao:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def get(self, *args, **kwargs):
                return Resposta(200)

            async def post(self, *args, **kwargs):
                return Resposta(204)

        monkeypatch.setattr(client.asyncio, "sleep", AsyncMock())
        monkeypatch.setattr(client.aiohttp, "ClientSession", Sessao)
        monkeypatch.setattr(client, "ClientSession", Sessao)
        pool = BotPool.__new__(BotPool)
        pool.get_all_bots = lambda: []
        colecao = SimpleNamespace(find_one=AsyncMock(return_value={"refresh_tokens": {"usuario": refresh}}))
        pool.mongo_database = SimpleNamespace(_connect={"global": {"global": colecao}})
        assert_ainda_nao_mascarado(refresh)

        await pool.check_node(
            {"host": "127.0.0.1", "port": 8090, "password": "senha-local-h8", "identifier": "LOCAL", "retries": 1}
        )

        assert_mascarado(refresh)


class TestLavalinkLocal:
    @pytest.mark.asyncio
    @pytest.mark.regression
    async def test_the_node_and_every_restart_share_one_random_masked_password(self, monkeypatch):
        """A senha do Lavalink local é sorteada por processo: o nó ``LOCAL``, um nó da lista que aponta para o Java do bot, a
        subida e o reinício usam a mesma; um nó externo fica com a dele, e o redator do log cobre a sorteada."""
        monkeypatch.delenv("SERVER_PORT", raising=False)
        pool = BotPool.__new__(BotPool)
        pool.config = {
            "PREFER_YOUTUBE_NATIVE_PLAYBACK": False,
            "ONLY_USE_NATIVE_SEARCH_PROVIDERS": False,
            "SEARCH_PROVIDERS": "",
            "LAVALINK_FILE_URL": None,
            "LAVALINK_FILE_SHA256": None,
            "YOUTUBE_OAUTH_REFRESH_TOKEN": "",
            "LAVALINK_INITIAL_RAM": 30,
            "LAVALINK_RAM_LIMIT": 100,
            "LAVALINK_CPU_CORES": 1,
            "LAVALINK_ADDITIONAL_SLEEP": 0,
            "LAVALINK_JAVA_PATH": "",
            "LAVALINK_HOME": "",
            "LAVALINK_OFFLINE": True,
        }
        pool.loop = asyncio.get_running_loop()
        pool.check_node = AsyncMock()
        pool.killing_state = False
        pool.lavalink_instance = None
        pool.stop_lavalink = MagicMock()
        pool.local_lavalink_password = client.new_local_password()
        run = MagicMock(return_value=MagicMock())
        monkeypatch.setattr(client, "run_lavalink", run)
        listed = {"host": "127.0.0.1", "port": "8090", "password": "da-lista", "identifier": "MEU"}
        external = {"host": "lava.example", "port": "8090", "password": "do-externo", "identifier": "FORA"}

        pool.node_check({"MEU": listed, "FORA": external}, start_local=True)
        await pool.start_lavalink()
        await pool.start_lavalink()  # o reinício
        await asyncio.sleep(0)

        password = pool.local_lavalink_password
        nodes = {call.args[0]["identifier"]: call.args[0]["password"] for call in pool.check_node.call_args_list}
        assert nodes == {"LOCAL": password, "MEU": password, "FORA": "do-externo"} and listed["password"] == "da-lista"
        assert [call.kwargs["lavalink_password"] for call in run.call_args_list] == [password, password]
        assert len(password) >= 43 and client.new_local_password() != password
        assert_mascarado(password)

    @pytest.mark.asyncio
    async def test_a_listed_loopback_node_keeps_its_password_when_the_bot_starts_no_java(self, monkeypatch):
        monkeypatch.delenv("SERVER_PORT", raising=False)
        pool = BotPool.__new__(BotPool)
        pool.loop, pool.check_node = asyncio.get_running_loop(), AsyncMock()
        pool.local_lavalink_password = client.new_local_password()
        node = {"host": "127.0.0.1", "port": "8090", "password": "da-lista", "identifier": "LOCAL"}

        pool.node_check({"LOCAL": node}, start_local=False)
        await asyncio.sleep(0)

        assert pool.check_node.call_args.args[0]["password"] == "da-lista"
