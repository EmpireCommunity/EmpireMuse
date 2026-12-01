"""Fiação de ``PANEL_TRUSTED_PROXY_CIDRS``: ``run_app`` entrega a mesma lista ao painel e ao ``ClientIpRouter``."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from empiremuse import web_app
from empiremuse.rules.client_ip import parse_trusted_proxy_cidrs

pytestmark = pytest.mark.critical

REDES = parse_trusted_proxy_cidrs("192.0.2.0/24")[0]


def test_build_panel_devolve_a_lista_configurada(monkeypatch) -> None:
    import empiremuse.panel as panel
    from tests.panel.helpers import local_config

    capturado = []
    monkeypatch.setattr(panel, "build_panel_app", lambda pool, settings: capturado.append(settings) or object())
    config = local_config(PANEL_TRUST_PROXY=True, PANEL_TRUSTED_PROXY_CIDRS="192.0.2.0/24")

    app = web_app._build_panel(MagicMock(), config, REDES)

    assert app is not None and capturado[0].trusted_proxy_networks is REDES


def test_build_panel_com_configuracao_invalida_nao_confia_em_ninguem(monkeypatch) -> None:
    app = web_app._build_panel(MagicMock(), {"PANEL_ENABLED": True, "PANEL_BASE_URL": "lixo"}, REDES)

    assert app is None


@pytest.mark.parametrize(
    ("painel_ativo", "confia", "esperado"), [(True, True, True), (True, False, False), (False, True, True)]
)
def test_run_app_entrega_a_lista_e_o_xheaders_ao_servidor(monkeypatch, painel_ativo, confia, esperado) -> None:
    capturado: dict = {}

    class ServidorFalso:
        def __init__(self, roteador, **kwargs):
            capturado["roteador"], capturado["kwargs"] = roteador, kwargs

        def listen(self, porta, address=None, **kwargs):
            capturado["porta"] = porta

    monkeypatch.setattr(web_app.tornado.httpserver, "HTTPServer", ServidorFalso)
    monkeypatch.setattr(web_app, "_build_panel", lambda pool, config, networks: object() if painel_ativo else None)
    monkeypatch.setattr(web_app, "make_router", lambda app, panel: app)
    monkeypatch.setenv("PORT", "18080")

    config = {"PORT": "18080", "PANEL_TRUST_PROXY": confia, "PANEL_TRUSTED_PROXY_CIDRS": "192.0.2.0/24"}
    web_app.run_app(SimpleNamespace(config=config), config=config)

    roteador = capturado["roteador"]
    assert isinstance(roteador, web_app.ClientIpRouter)
    assert roteador.trusted_networks == REDES and roteador.trust_proxy is esperado
    assert capturado["kwargs"]["xheaders"] is esperado


def test_cidrs_invalidos_avisam_uma_vez_com_generico_ativo(monkeypatch, caplog):
    from tests.panel.helpers import local_config

    monkeypatch.setattr("empiremuse.panel.build_panel_app", lambda *args: object())
    monkeypatch.setattr(web_app, "make_router", lambda app, panel: app)
    monkeypatch.setattr(web_app.tornado.httpserver, "HTTPServer", lambda *args, **kwargs: MagicMock())
    config = local_config(PORT="6000", PANEL_TRUSTED_PROXY_CIDRS="192.0.2.0/24,invalid")
    web_app.run_app(SimpleNamespace(database=None), config=config)
    warnings = [record for record in caplog.records if "CIDR" in record.message]
    assert len(warnings) == 1


def _requisicao(par: str, cabecalhos: dict[str, str], remote_ip: str | None = None) -> SimpleNamespace:
    """``remote_ip`` é o que o servidor já resolveu (pode ser forjado via X-Forwarded-For); o par TCP é ``par``."""
    soquete = SimpleNamespace(getpeername=lambda: (par, 40000))
    return SimpleNamespace(
        headers=cabecalhos,
        remote_ip=remote_ip or par,
        connection=SimpleNamespace(stream=SimpleNamespace(socket=soquete)),
    )


def test_router_avisa_uma_vez_por_processo_do_proxy_privado_fora_da_lista(caplog) -> None:
    padrao = parse_trusted_proxy_cidrs("")[0]
    roteador = web_app.ClientIpRouter(MagicMock(), True, padrao)
    primeira = _requisicao("10.0.0.5", {"CF-Connecting-IP": "203.0.113.7"}, remote_ip="203.0.113.8")  # valor forjado
    segunda = _requisicao("192.168.1.9", {"X-Real-IP": "203.0.113.8"})

    with caplog.at_level("WARNING", logger=web_app.logger.name):
        roteador.find_handler(primeira)
        roteador.find_handler(segunda)

    avisos = [r for r in caplog.records if "PANEL_TRUSTED_PROXY_CIDRS" in r.getMessage()]
    assert len(avisos) == 1
    assert "10.0.0.5" not in avisos[0].getMessage() and "203.0.113.7" not in avisos[0].getMessage()
    assert primeira.remote_ip == "10.0.0.5"  # o cabeçalho e o remote_ip forjado foram ignorados: vale o IP do par


def test_router_nao_avisa_com_par_confiavel_nem_sem_proxy_ligado(caplog) -> None:
    padrao = parse_trusted_proxy_cidrs("")[0]
    confiavel = web_app.ClientIpRouter(MagicMock(), True, padrao)
    desligado = web_app.ClientIpRouter(MagicMock(), False, padrao)

    with caplog.at_level("WARNING", logger=web_app.logger.name):
        confiavel.find_handler(_requisicao("172.18.0.2", {"CF-Connecting-IP": "203.0.113.7"}))
        desligado.find_handler(_requisicao("10.0.0.5", {"CF-Connecting-IP": "203.0.113.7"}))

    assert not [r for r in caplog.records if "PANEL_TRUSTED_PROXY_CIDRS" in r.getMessage()]
