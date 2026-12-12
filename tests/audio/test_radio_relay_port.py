"""``RADIO_RELAY_PORT`` no relay e na subida: a porta fixa é usada, ocupada falha alto (sem cair na efêmera), vazia segue efêmera, e com um
token VÁLIDO só ``GET /r/<token>`` abre a estação (o filtro de saída do host só vê IP:porta; quem impõe método e caminho é o relay)."""

import asyncio
import logging
import socket
from types import SimpleNamespace

import pytest

from empiremuse.logs.boot import BootReport
from empiremuse.utils import client
from empiremuse.utils.client import BotPool
from empiremuse.utils.radio.relay import RadioRelay, RelayStartError
from tests.audio.test_radio_relay import MP3, Station, fetch, relay, sends

pytestmark = pytest.mark.critical

HEAD = b"HTTP/1.0 200 OK\r\nContent-Type: audio/mpeg\r\n\r\n"


def unused_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def hold(host: str) -> socket.socket:
    """Um processo local que chegou antes: escuta na porta (sem SO_REUSEADDR)."""
    holder = socket.socket()
    holder.bind((host, 0))
    holder.listen()
    return holder


class TestFixedPort:
    @pytest.mark.asyncio
    async def test_the_fixed_port_is_used_on_loopback_only(self):
        port = unused_port()
        async with relay(port=port) as r:
            token = r.register("http://radio.example:8000/live", codec="MP3", bitrate=128)

            assert r.port == port and r._server.sockets[0].getsockname() == ("127.0.0.1", port)
            assert r.local_url(token) == f"http://127.0.0.1:{port}/r/{token}"

    @pytest.mark.asyncio
    async def test_empty_keeps_the_ephemeral_port(self):
        async with relay() as r:
            assert r.fixed_port == 0 and r.port > 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("holder_host", ["127.0.0.1", "0.0.0.0"])
    async def test_a_busy_port_fails_loud_and_never_falls_back(self, holder_host):
        holder = hold(holder_host)
        port = holder.getsockname()[1]
        r = RadioRelay(port=port)
        token = r.register("http://radio.example:8000/live", codec="MP3", bitrate=128)
        try:
            with pytest.raises(RelayStartError) as error:
                await r.start()
            with pytest.raises(RelayStartError):
                await r.ensure_started()  # a subida sob demanda também não cai na efêmera
        finally:
            holder.close()

        assert r.port == 0 and r._server is None
        assert f"127.0.0.1:{port}" in str(error.value) and "EADDRINUSE" in str(error.value)
        assert token not in str(error.value)


class TestOnlyTheExactRequestAnswers:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "line",
        [
            "POST /r/{t} HTTP/1.0",
            "HEAD /r/{t} HTTP/1.0",
            "CONNECT /r/{t} HTTP/1.0",
            "get /r/{t} HTTP/1.0",
            "GET /r/{t}A HTTP/1.0",
            "GET /r/{t}/ HTTP/1.0",
            "GET /x/{t} HTTP/1.0",
            "GET /r/{t}?x=1 HTTP/1.0",
            "GET /r/{t} HTTP/2.0",
        ],
    )
    async def test_a_valid_token_with_another_method_or_path_is_closed_without_touching_the_station(self, line):
        async with Station(sends(HEAD, MP3 + b"data")) as station, relay(port=unused_port()) as r:
            token = r.register(station.url, codec="MP3", bitrate=128)
            reader, writer = await asyncio.open_connection("127.0.0.1", r.port)
            writer.write(line.format(t=token).encode() + b"\r\n\r\n")
            await writer.drain()
            data = await asyncio.wait_for(reader.read(), 3)
            writer.close()

        assert data == b"" and station.connections == 0 and not r.touched(token)

    @pytest.mark.asyncio
    async def test_the_exact_request_plays(self):
        async with Station(sends(HEAD, MP3 + b"data")) as station, relay(port=unused_port()) as r:
            token = r.register(station.url, codec="MP3", bitrate=128)
            head, body = await fetch(r, token)

        assert head.startswith(b"HTTP/1.0 200") and body.startswith(MP3)


class TestBoot:
    """``BotPool._open_fixed_relay``: com a porta definida o relay abre na subida; falha = ERROR e ``False`` (o ``setup`` sai com 1)."""

    @pytest.fixture(autouse=True)
    def no_kernel_range(self, monkeypatch, tmp_path):
        """Sem ``/proc``: a porta livre dos testes é efêmera e, no host real, sairia o aviso da faixa."""
        self.range_file = tmp_path / "ip_local_port_range"
        monkeypatch.setattr(client, "LOCAL_PORT_RANGE_FILE", self.range_file)

    @staticmethod
    def open_at_boot(relay_port: int, servers: dict | None = None, *, start_local: bool = False):
        loop = asyncio.new_event_loop()
        pool = SimpleNamespace(radio=SimpleNamespace(relay=RadioRelay(port=relay_port)), loop=loop)
        try:
            ok = BotPool._open_fixed_relay(pool, BootReport(logging.getLogger("boot-test")), servers or {}, start_local)
            if pool.radio.relay._server is not None:
                loop.run_until_complete(pool.radio.relay.close())
        finally:
            loop.close()
        return ok, pool.radio.relay

    def test_without_the_variable_nothing_opens_at_boot(self):
        ok, r = self.open_at_boot(0)

        assert ok and r.port == 0

    def test_with_the_variable_the_relay_opens_and_the_log_has_only_the_address(self, caplog):
        port = unused_port()
        with caplog.at_level(logging.INFO, logger="boot-test"):
            ok, r = self.open_at_boot(port)

        assert ok and r.port == port
        assert caplog.messages == [f"Relay das rádios: relay em 127.0.0.1:{port}"]

    @pytest.mark.regression
    def test_a_port_the_system_may_hand_out_only_warns(self, caplog):
        port = unused_port()
        self.range_file.write_text(f"{port}\t{port}\n")
        with caplog.at_level(logging.INFO, logger="boot-test"):
            ok, r = self.open_at_boot(port)

        assert ok and r.port == port
        assert [record.levelno for record in caplog.records] == [logging.WARNING, logging.INFO]
        assert "RADIO_RELAY_PORT" in caplog.messages[0]

    def test_a_busy_port_is_an_error_at_boot(self, caplog):
        holder = hold("127.0.0.1")
        try:
            with caplog.at_level(logging.INFO, logger="boot-test"):
                ok, r = self.open_at_boot(holder.getsockname()[1])
        finally:
            holder.close()

        assert not ok and r.port == 0
        assert [record.levelno for record in caplog.records] == [logging.ERROR]

    @pytest.mark.parametrize(
        ("servers", "start_local", "relay_port"),
        [({"LOCAL": {"host": "127.0.0.1", "port": "2333"}}, False, 2333), ({}, True, 8090)],
    )
    def test_the_port_of_a_local_lavalink_is_an_error_at_boot(
        self, caplog, monkeypatch, servers, start_local, relay_port
    ):
        monkeypatch.delenv("SERVER_PORT", raising=False)
        with caplog.at_level(logging.INFO, logger="boot-test"):
            ok, r = self.open_at_boot(relay_port, servers, start_local=start_local)

        assert not ok and r._server is None
        assert [record.levelno for record in caplog.records] == [logging.ERROR] and "Lavalink" in caplog.text
