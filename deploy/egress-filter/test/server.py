#!/usr/bin/env python3
"""Servidores de teste do filtro de saída. Cada argumento é `tcp|udp:ENDEREÇO:PORTA[:modo]`; ENDEREÇO IPv6 vai entre colchetes.

Modos TCP: `ok` (responde "ok" e fecha), `redirect` (HTTP 302 para http://10.9.9.9:8081/secret), `secret` (HTTP 200 "SECRET").
UDP responde "ok" a qualquer datagrama. Roda como root dentro de um netns descartável do CI.
"""

import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    mode = "secret"

    def do_GET(self) -> None:
        if self.mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "http://10.9.9.9:8081/secret")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b"SECRET" if self.mode == "secret" else b"PUBLIC"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: object) -> None:
        pass


def parse(spec: str) -> tuple[str, str, int, str]:
    proto, rest = spec.split(":", 1)
    if rest.startswith("["):
        addr, tail = rest[1:].split("]", 1)
        parts = tail.lstrip(":").split(":")
    else:
        addr, _, tail = rest.partition(":")
        parts = tail.split(":")
    return proto, addr, int(parts[0]), parts[1] if len(parts) > 1 else "ok"


def serve_tcp(addr: str, port: int, mode: str) -> None:
    family = socket.AF_INET6 if ":" in addr else socket.AF_INET
    if mode in ("redirect", "secret", "public"):
        handler = type("H", (Handler,), {"mode": mode})

        class Server(ThreadingHTTPServer):
            address_family = family

        Server((addr, port), handler).serve_forever()
        return
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((addr, port))
    sock.listen(16)
    while True:
        conn, _ = sock.accept()
        try:
            conn.sendall(b"ok")
        except OSError:
            pass
        conn.close()


def serve_udp(addr: str, port: int) -> None:
    family = socket.AF_INET6 if ":" in addr else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_DGRAM)
    sock.bind((addr, port))
    while True:
        _, peer = sock.recvfrom(512)
        sock.sendto(b"ok", peer)


for item in sys.argv[1:]:
    proto, address, port_number, mode_name = parse(item)
    target = serve_udp if proto == "udp" else serve_tcp
    args = (address, port_number) if proto == "udp" else (address, port_number, mode_name)
    threading.Thread(target=target, args=args, daemon=True).start()
threading.Event().wait()
