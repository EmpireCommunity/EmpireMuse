"""A porta fixa do relay das rádios ao vivo (``RADIO_RELAY_PORT``).

Vazio ou ``0`` = porta efêmera (o comportamento de sempre). Com um valor, o relay escuta só em ``127.0.0.1`` nessa porta, para um filtro de saída
por porta no host poder liberar exatamente esse destino. Valor inválido é erro de configuração: nunca cai para a efêmera.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from empiremuse.rules.lavalink import is_loopback_host

MIN_RELAY_PORT = 1024
MAX_RELAY_PORT = 65535
EPHEMERAL = 0
MAX_PORT_DIGITS = 10


class RelayPortError(ValueError):
    """``RADIO_RELAY_PORT`` inválida. A mensagem cita a variável e o valor (uma porta não é segredo)."""


def parse_relay_port(value: object, *, web_port: int) -> int:
    """A porta do relay, ou ``EPHEMERAL``. Levanta ``RelayPortError`` para texto, ``bool``, fora de 1024-65535 ou igual à porta web."""
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return EPHEMERAL
    if isinstance(value, bool) or not isinstance(value, (int, str)):  # true/1.5/lista do config.json não são porta
        raise RelayPortError(f"RADIO_RELAY_PORT deve ser um número de porta, mas recebeu {value!r}.")
    text = str(value).strip()
    if not (
        text.isascii() and text.isdigit() and len(text) <= MAX_PORT_DIGITS
    ):  # o ``int`` aceitaria "+28080", "28_080" e "２８０８０"
        raise RelayPortError(f"RADIO_RELAY_PORT deve ser um número de porta, mas recebeu {str(value)[:40]!r}.")
    port = int(text)
    if port == EPHEMERAL:
        return EPHEMERAL
    if not MIN_RELAY_PORT <= port <= MAX_RELAY_PORT:
        raise RelayPortError(
            f"RADIO_RELAY_PORT deve estar entre {MIN_RELAY_PORT} e {MAX_RELAY_PORT} (ou vazia), mas recebeu {port}."
        )
    if port == web_port:
        raise RelayPortError(f"RADIO_RELAY_PORT ({port}) não pode ser a mesma porta do servidor web (PORT).")
    return port


def parse_port_range(text: str) -> tuple[int, int] | None:
    """O par de ``net.ipv4.ip_local_port_range`` ("32768\t60999"); ``None`` se não for legível."""
    parts = text.split()
    if len(parts) != 2 or not all(part.isascii() and part.isdigit() for part in parts):
        return None
    return int(parts[0]), int(parts[1])


def in_port_range(port: int, port_range: tuple[int, int]) -> bool:
    """A porta está na faixa (pontas incluídas) que o sistema sorteia para conexões de saída e portas efêmeras?"""
    low, high = port_range
    return low <= port <= high


def local_lavalink_ports(nodes: Iterable[Mapping[str, object]], embedded_port: object | None) -> frozenset[int]:
    """As portas dos nós Lavalink em loopback (e do Lavalink embutido, quando ele sobe). Porta ilegível é ignorada: aqui só se evita colisão."""
    candidates = [node.get("port") for node in nodes if is_loopback_host(node.get("host"))]
    if embedded_port is not None:
        candidates.append(embedded_port)
    ports = set()
    for candidate in candidates:
        try:
            ports.add(int(str(candidate).strip()))
        except ValueError:
            continue
    return frozenset(ports)
