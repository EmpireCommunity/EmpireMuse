"""``RADIO_RELAY_PORT``: vazio/0 = efêmera; valor válido vira a porta; inválido é erro (nunca cai para a efêmera)."""

import pytest

from empiremuse.rules.relay_port import (
    EPHEMERAL,
    RelayPortError,
    in_port_range,
    local_lavalink_ports,
    parse_port_range,
    parse_relay_port,
)

pytestmark = pytest.mark.critical

WEB = 6000


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, EPHEMERAL), ("", EPHEMERAL), ("  ", EPHEMERAL), ("0", EPHEMERAL), (0, EPHEMERAL),
     ("28080", 28080), (" 28080 ", 28080), (28080, 28080), ("1024", 1024), ("65535", 65535)],
)  # fmt: skip
def test_valid_values(value, expected):
    assert parse_relay_port(value, web_port=WEB) == expected


@pytest.mark.parametrize(
    "value",
    [
        "abc",
        "28080x",
        "80",
        "1023",
        "65536",
        "-1",
        "+28080",
        "28_080",
        "２８０８０",
        "٢٨٠٨٠",
        "9" * 5000,
        True,
        1.5,
        [28080],
    ],
)
def test_invalid_values_are_an_error(value):
    with pytest.raises(RelayPortError, match="RADIO_RELAY_PORT"):
        parse_relay_port(value, web_port=WEB)


def test_the_web_port_is_refused():
    with pytest.raises(RelayPortError, match="PORT"):
        parse_relay_port("6000", web_port=WEB)


@pytest.mark.parametrize(
    ("text", "expected"), [("32768\t60999\n", (32768, 60999)), ("", None), ("a b", None), ("1", None)]
)
def test_the_kernel_port_range_is_read_or_ignored(text, expected):
    assert parse_port_range(text) == expected


@pytest.mark.parametrize(("port", "inside"), [(32767, False), (32768, True), (60999, True), (61000, False)])
def test_the_port_range_includes_both_ends(port, inside):
    assert in_port_range(port, (32768, 60999)) is inside


def test_lavalink_ports_only_count_loopback_nodes_and_the_embedded_one():
    nodes = [
        {"host": "127.0.0.1", "port": "2333"},
        {"host": "localhost", "port": 2444},
        {"host": "lava.example", "port": "2555"},  # remoto: não colide com o relay
        {"host": "127.0.0.1", "port": "{SERVER_PORT}"},  # ilegível: ignorado
    ]

    assert local_lavalink_ports(nodes, "8090") == {2333, 2444, 8090}
    assert local_lavalink_ports(nodes, None) == {2333, 2444}
