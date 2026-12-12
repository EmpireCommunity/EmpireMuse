"""A checagem de subida do filtro de saída em container (``empiremuse/egress_lock.py``), com uma ``/sys/class/net`` de mentira."""

import json
from pathlib import Path

import pytest

from empiremuse import __main__ as entrypoint
from empiremuse import egress_lock

pytestmark = pytest.mark.critical

MAC_A = "02:45:4d:00:00:01"
MAC_B = "02:45:4d:00:00:02"
UP = "0x1003"
DOWN = "0x1002"


def write_lock(tmp_path: Path, content: object) -> Path:
    lock = tmp_path / "trava.json"
    lock.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    return lock


def net_dir(tmp_path: Path, **interfaces: tuple[str, str]) -> Path:
    directory = tmp_path / "net"
    directory.mkdir()
    (directory / "bonding_masters").write_text("", encoding="ascii")
    for name, (flags, mac) in {"lo": ("0x9", "00:00:00:00:00:00"), **interfaces}.items():
        (directory / name).mkdir()
        (directory / name / "flags").write_text(f"{flags}\n", encoding="ascii")
        (directory / name / "address").write_text(f"{mac}\n", encoding="ascii")
    return directory


def test_without_the_lock_mounted_nothing_is_checked(tmp_path):
    assert egress_lock.check(tmp_path / "trava.json", tmp_path / "sem-sysfs") is False


def test_every_active_interface_in_the_lock_passes_and_inactive_tunnels_do_not_count(tmp_path):
    lock = write_lock(tmp_path, {"version": 1, "macs": [MAC_A, MAC_B]})
    net = net_dir(tmp_path, eth0=(UP, MAC_A), eth1=(UP, MAC_B.upper()), tunl0=(DOWN, "0.0.0.0"))

    assert egress_lock.check(lock, net) is True


def test_one_active_interface_out_of_the_lock_refuses_and_is_named(tmp_path):
    lock = write_lock(tmp_path, {"version": 1, "macs": [MAC_A]})
    net = net_dir(tmp_path, eth0=(UP, MAC_A), eth1=(UP, "9a:77:1c:2c:aa:5e"))

    with pytest.raises(egress_lock.EgressLockError, match="eth1"):
        egress_lock.check(lock, net)


def test_no_active_interface_is_not_an_approval(tmp_path):
    lock = write_lock(tmp_path, {"version": 1, "macs": [MAC_A]})

    with pytest.raises(egress_lock.EgressLockError):
        egress_lock.check(lock, net_dir(tmp_path))


@pytest.mark.parametrize(
    "content",
    ["", "[]", {"version": 2, "macs": [MAC_A]}, {"version": 1, "macs": []}, {"version": 1, "macs": ["qualquer"]}],
)
def test_an_unreadable_lock_refuses(tmp_path, content):
    lock = write_lock(tmp_path, content)

    with pytest.raises(egress_lock.EgressLockError):
        egress_lock.check(lock, net_dir(tmp_path, eth0=(UP, MAC_A)))


def test_a_directory_in_place_of_the_lock_refuses(tmp_path):
    # É o que o Docker cria no host quando o volume é escrito na forma curta e a trava não existe.
    lock = tmp_path / "trava.json"
    lock.mkdir()

    with pytest.raises(egress_lock.EgressLockError):
        egress_lock.check(lock, net_dir(tmp_path, eth0=(UP, MAC_A)))


def test_main_stops_before_anything_else_when_the_lock_does_not_match(tmp_path, monkeypatch, capsys):
    lock = write_lock(tmp_path, {"version": 1, "macs": [MAC_A]})
    net = net_dir(tmp_path, eth0=(UP, MAC_B))
    later: list[str] = []
    monkeypatch.setattr(egress_lock.enforce, "__defaults__", (lock, net))
    monkeypatch.setattr(entrypoint, "harden_process", lambda: later.append("harden"))
    monkeypatch.setattr(entrypoint.boot_guard, "run", lambda *_: later.append("boot_guard"))

    with pytest.raises(SystemExit) as stopped:
        entrypoint.main()

    assert stopped.value.code == egress_lock.EXIT_CONFIG
    assert later == []
    assert "eth0" in capsys.readouterr().err
