"""As portas do bot que o check do filtro de saída do modo host resolve (``deploy/egress-filter/check-egress-env.py``)."""

import importlib.util
import json
import os
from io import StringIO
from pathlib import Path
from types import ModuleType

import pytest
from dotenv import dotenv_values

from empiremuse import config_loader

pytestmark = pytest.mark.critical

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "egress-filter" / "check-egress-env.py"


def load_check() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_egress_env", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check = load_check()


@pytest.fixture
def home(tmp_path) -> Path:
    directory = tmp_path / "home"
    directory.mkdir()
    return directory


def resolve(home: Path, *, dotenv: str | None = None, config: object = None, **environment) -> tuple[int, int, int]:
    if dotenv is not None:
        (home / ".env").write_text(dotenv, encoding="utf-8")
    if config is not None:
        (home / "config.json").write_text(json.dumps(config), encoding="utf-8")
    return check.resolve_ports(json.dumps({"EMPIREMUSE_HOME": str(home), **environment}), str(home))


@pytest.mark.regression
def test_the_runtime_files_win_over_the_environment_in_the_order_the_bot_uses(home):
    environment = {"PORT": "6000", "RADIO_RELAY_PORT": "8765"}

    assert resolve(home, **environment) == (6000, 8090, 8765)
    assert resolve(home, config={"PORT": 6100, "RADIO_RELAY_PORT": 8766}, **environment) == (6100, 8090, 8766)
    assert resolve(home, dotenv="RADIO_RELAY_PORT=8767\n", **environment) == (6100, 8090, 8767)


def test_the_resolution_matches_the_loader_of_the_bot(home, monkeypatch):
    environment = {"EMPIREMUSE_HOME": str(home), "PORT": "6001", "SERVER_PORT": "8091", "RADIO_RELAY_PORT": "8765"}
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(config_loader, "dotenv_values", dotenv_values)  # o conftest o troca por um leitor vazio
    dotenv = "PORT\nexport RADIO_RELAY_PORT = \"${SERVER_PORT}\" # relay\n'OUTRA'='x'\nSERVER_PORT=1\n"

    web, lavalink, relay = resolve(home, dotenv=dotenv, config={"PORT": 6100}, **environment)
    loaded = config_loader.load_config()

    assert (web, relay) == (6001, 8091)
    assert (config_loader.resolve_port(loaded["PORT"]), loaded["RADIO_RELAY_PORT"]) == (web, relay)
    assert lavalink == 8091  # o Lavalink só lê o ambiente, nunca o .env


@pytest.mark.parametrize(
    ("dotenv", "relay"),
    [
        ("RADIO_RELAY_PORT # sem valor\n", 0),
        ("RADIO_RELAY_PORT=\n", 0),
        ("RADIO_RELAY_PORT= # nada\n", 0),
        ("OUTRA=a#b #c\nRADIO_RELAY_PORT=8799 \t # relay #1\n", 8799),
        ("RADIO_RELAY_PORT=8800\nRADIO_RELAY_PORT='8801' # o último vale\n", 8801),
        ("SERVER_PORT=8802\nRADIO_RELAY_PORT=${SERVER_PORT}\n", 8802),
        ("RADIO_RELAY_PORT=${PORT:-8803}\n", 8803),
        ("PORT=\nRADIO_RELAY_PORT=${PORT:-8803}\n", 0),
    ],
)
def test_the_dotenv_is_read_like_python_dotenv(home, monkeypatch, dotenv, relay):
    for name in check.PORT_NAMES:
        monkeypatch.delenv(name, raising=False)

    assert resolve(home, dotenv=dotenv)[2] == relay
    assert int(dotenv_values(stream=StringIO(dotenv))["RADIO_RELAY_PORT"] or 0) == relay


@pytest.mark.parametrize(
    "dotenv",
    [
        "RADIO_RELAY_PORT=${OUTRA:-8765}\n",
        'RADIO_RELAY_PORT="87\\x365"\n',
        'DESCRICAO="começa aqui\nRADIO_RELAY_PORT=8765\ntermina aqui"\n',
        "﻿RADIO_RELAY_PORT=8765\n",
        "=8765\n",
        "RADIO_RELAY_PORT=${PORT}${PORT}\n",
        "DESCRICAO=" + " " * 4096 + "\n",
        "RADIO_RELAY_PORT\x1c=8765\n",
        "'NOTA\nRADIO_RELAY_PORT=8765\n'X'=1\n",
    ],
)
def test_a_dotenv_that_cannot_be_read_for_sure_is_refused_without_showing_it(home, dotenv):
    with pytest.raises(check.EnvError) as refused:
        resolve(home, dotenv=f"TOKEN=nao-pode-sair\n{dotenv}")

    assert "nao-pode-sair" not in str(refused.value)


@pytest.mark.regression
@pytest.mark.parametrize("value", ["+8765", "8_765", "８７６５"])
def test_a_port_is_only_ascii_digits_in_both_env_formats_and_in_the_runtime_dir(home, value):
    as_json = json.dumps({"EMPIREMUSE_HOME": str(home), "RADIO_RELAY_PORT": value})
    as_lines = f"EMPIREMUSE_HOME={home}\nRADIO_RELAY_PORT={value}\n"

    for text in (as_json, as_lines):
        with pytest.raises(check.EnvError, match="RADIO_RELAY_PORT"):
            check.resolve_ports(text, str(home))
    with pytest.raises(check.EnvError, match="RADIO_RELAY_PORT"):
        resolve(home, dotenv=f"RADIO_RELAY_PORT={value}\n")


@pytest.mark.parametrize("relay", [True, 8765.0, 80, 70000, 6000])
def test_a_relay_the_bot_refuses_is_refused(home, relay):
    with pytest.raises(check.EnvError, match="RADIO_RELAY_PORT"):
        resolve(home, config={"RADIO_RELAY_PORT": relay})


def test_the_runtime_dir_has_to_be_the_home_of_the_bot(home, tmp_path):
    other = tmp_path / "outra"
    other.mkdir()
    (home / ".env").write_text("RADIO_RELAY_PORT=8765\n")
    in_unit = json.dumps({"EMPIREMUSE_HOME": "/data"})

    assert check.resolve_ports(in_unit, f"{home}:/data") == (6000, 8090, 8765)
    for text, spec in (
        (json.dumps({"EMPIREMUSE_HOME": str(home)}), str(other)),
        (in_unit, f"{home}:/outra"),
        (json.dumps({"PORT": "6000"}), str(home)),
    ):
        with pytest.raises(check.EnvError, match="EMPIREMUSE_HOME"):
            check.resolve_ports(text, spec)


def test_a_runtime_file_that_is_not_a_plain_small_file_is_refused(home, tmp_path):
    target = tmp_path / "alvo"
    target.write_text("RADIO_RELAY_PORT=8765\n")
    dotenv = home / ".env"
    big = "#" * (check.MAX_FILE_BYTES + 1)

    for create in (
        lambda: dotenv.symlink_to(target),
        lambda: os.mkfifo(dotenv),
        dotenv.mkdir,
        lambda: dotenv.write_text(big),
    ):
        create()
        with pytest.raises(check.EnvError, match=r"\.env"):
            resolve(home)
        if dotenv.is_dir():
            dotenv.rmdir()
        else:
            dotenv.unlink()


@pytest.mark.parametrize("config", ["[]", "{", "[" * 100_000])
def test_a_broken_config_json_is_refused(home, config):
    (home / "config.json").write_text(config)

    with pytest.raises(check.EnvError, match=r"config\.json"):
        resolve(home)
