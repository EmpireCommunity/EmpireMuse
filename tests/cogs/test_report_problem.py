"""Botão "Reportar um problema" (T-1250): no ``/about`` e no erro inesperado, só com um link ``https`` válido."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest

from empiremuse.cogs import error_handler, misc
from empiremuse.i18n.service import get_i18n
from empiremuse.utils import branding
from tests.cogs.test_sobre_exibicao import InteracaoDoSobre, ProcessoFalso, bot_do_sobre

LINKS = [(branding.REPORT_PROBLEM_URL, [branding.REPORT_PROBLEM_URL]), ("", []), ("http://exemplo.org", [])]


def report_urls(components):
    return [button.url for button in components if button.label in ("Reportar um problema", "Report a problem")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("link", "shown"), LINKS)
async def test_about(monkeypatch, link, shown):
    bot, inter = bot_do_sobre(), InteracaoDoSobre()
    bot.config["REPORT_PROBLEM_URL"], bot.pool.i18n = link, get_i18n()
    bot.loop = MagicMock()
    bot.loop.create_task.side_effect = lambda task: task.close()
    inter.guild, inter.edit_original_message = None, AsyncMock()
    monkeypatch.setattr(misc, "select_bot_pool", AsyncMock(return_value=(inter, bot)))
    monkeypatch.setattr(misc, "psutil", NS(Process=ProcessoFalso))
    monkeypatch.setattr(misc, "getpid", lambda: 111)

    await misc.Misc.about.callback(self=misc.Misc(bot), interaction=inter)

    assert report_urls(inter.edit_original_message.await_args.kwargs["components"]) == shown


@pytest.mark.asyncio
@pytest.mark.parametrize(("link", "shown"), LINKS)
async def test_unexpected_error(monkeypatch, link, shown):
    config = {"AUTO_ERROR_REPORT_WEBHOOK": "", "ERROR_REPORT_WEBHOOK": "", "SUPPORT_SERVER": "https://exemplo.org/s"}
    bot = NS(config={**config, "REPORT_PROBLEM_URL": link}, pool=NS(i18n=get_i18n()), user=NS(mention="<@1>"))
    sent = AsyncMock()
    monkeypatch.setattr(error_handler, "send_message", sent)
    inter = MagicMock(guild=None, player_deferred_publicly=False)

    await error_handler.ErrorHandler(bot).process_interaction_error(inter, RuntimeError("x"))

    components = sent.await_args.kwargs["components"]
    assert components[0].label == "Servidor de suporte"
    assert report_urls(components) == shown
