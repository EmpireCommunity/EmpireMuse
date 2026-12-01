"""``RADIO_RELAY_PORT`` no ``config_loader``: vazio = efêmera (0), válido vira inteiro e inválido impede a partida."""

import pytest

from empiremuse import config_loader

pytestmark = pytest.mark.critical


@pytest.fixture
def home(monkeypatch, tmp_path):
    pasta, cwd = tmp_path / "home", tmp_path / "cwd"
    pasta.mkdir()
    cwd.mkdir()
    monkeypatch.setenv("EMPIREMUSE_HOME", str(pasta))
    monkeypatch.chdir(cwd)
    for name in ("RADIO_RELAY_PORT", "PORT", "SERVER_PORT"):
        monkeypatch.delenv(name, raising=False)
    return pasta


@pytest.mark.parametrize(("value", "expected"), [(None, 0), ("", 0), ("28080", 28080)])
def test_valid_values_load(home, monkeypatch, value, expected):
    if value is not None:
        monkeypatch.setenv("RADIO_RELAY_PORT", value)

    assert config_loader.load_config()["RADIO_RELAY_PORT"] == expected


@pytest.mark.parametrize(("value", "port"), [("texto", None), ("80", None), ("7000", "7000")])
def test_an_invalid_value_stops_the_boot_with_a_clear_error(home, monkeypatch, value, port):
    monkeypatch.setenv("RADIO_RELAY_PORT", value)
    if port is not None:
        monkeypatch.setenv("PORT", port)

    with pytest.raises(Exception, match="RADIO_RELAY_PORT") as erro:
        config_loader.load_config()
    assert "configuração inválida" in str(erro.value)
