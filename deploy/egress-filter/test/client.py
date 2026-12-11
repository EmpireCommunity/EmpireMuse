#!/usr/bin/env python3
"""Clientes Python do teste do filtro de saída. Imprime `OK`, `BODY:<texto>` ou `BLOCKED:<tipo do erro>` (nunca levanta; o tipo distingue recusa imediata de timeout, sem medir o relógio).

client.py tcp HOST PORT        socket.create_connection e lê o "ok" do servidor
client.py asyncio HOST PORT    o mesmo com asyncio.open_connection (o caminho do aiohttp)
client.py udp HOST PORT        envia um datagrama e espera a resposta
client.py udp-send HOST PORT   só envia (broadcast/multicast): OK se o envio foi aceito
client.py http URL             urllib, seguindo redirecionamentos
"""

import asyncio
import socket
import sys
import urllib.request

TIMEOUT = 1.0


def tcp(host: str, port: int) -> str:
    with socket.create_connection((host, port), timeout=TIMEOUT) as conn:
        conn.settimeout(TIMEOUT)
        reply = b""
        while len(reply) < 2:  # TCP é fluxo de bytes: um "ok" pode chegar em dois pedaços
            chunk = conn.recv(8)
            if not chunk:
                break
            reply += chunk
        return "OK" if reply.startswith(b"ok") else "BLOCKED:semresposta"


async def asyncio_tcp(host: str, port: int) -> str:
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), TIMEOUT)
    data = b""
    while len(data) < 2:
        chunk = await asyncio.wait_for(reader.read(8), TIMEOUT)
        if not chunk:
            break
        data += chunk
    writer.close()
    return "OK" if data.startswith(b"ok") else "BLOCKED:semresposta"


def udp(host: str, port: int, expect_reply: bool) -> str:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.settimeout(TIMEOUT)
        sock.setsockopt(
            socket.SOL_SOCKET, socket.SO_BROADCAST, 1
        )  # broadcast e multicast respondem como unicast: o servidor devolve "ok"
        sock.sendto(b"hi", (host, port))
        if not expect_reply:
            return "OK"
        return "OK" if sock.recv(8).startswith(b"ok") else "BLOCKED:semresposta"


def http(url: str) -> str:
    with urllib.request.urlopen(url, timeout=TIMEOUT * 3) as reply:  # noqa: S310 (teste local)
        return "BODY:" + reply.read(16).decode("ascii", "replace")


def main() -> str:
    if not sys.argv[1:]:
        return "BLOCKED:modo"
    mode, *args = sys.argv[1:]
    try:
        if mode == "tcp":
            return tcp(args[0], int(args[1]))
        if mode == "asyncio":
            return asyncio.run(asyncio_tcp(args[0], int(args[1])))
        if mode in ("udp", "udp-send"):
            return udp(args[0], int(args[1]), mode == "udp")
        if mode == "http":
            return http(args[0])
    except OSError as error:  # inclui TimeoutError e ConnectionRefusedError
        return "BLOCKED:" + type(error).__name__
    except ValueError:
        return "BLOCKED:ValueError"
    return "BLOCKED:modo"


sys.stdout.write(main() + "\n")
