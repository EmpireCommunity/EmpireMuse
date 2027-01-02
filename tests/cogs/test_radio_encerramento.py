"""O encerramento do pool fecha as rádios (CodeRabbit #200): ticker, health check, relay e tarefas param antes de os bots fecharem."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_pool_shutdown_closes_the_radios_before_closing_the_bots():
    from empiremuse.utils.client import BotPool

    order = []
    closing_bot = SimpleNamespace(is_closed=lambda: False, close=AsyncMock(side_effect=lambda: order.append("bot")))
    pool = SimpleNamespace(
        heartbeat_task=None,
        logs_task=None,
        update_watch_task=None,
        version_check_task=None,
        playlist_icons_task=None,
        helper_watch_tasks=set(),
        jukebox_panel=None,
        i18n=SimpleNamespace(close=lambda: None),
        get_all_bots=lambda: [closing_bot],
        lavalink_instance=None,
        usage=None,
        user_bans=None,
        player_control=SimpleNamespace(aclose=AsyncMock(side_effect=lambda: order.append("player"))),
        radio=SimpleNamespace(manager=SimpleNamespace(close=AsyncMock(side_effect=lambda: order.append("radio")))),
    )

    await BotPool.shutdown(pool)

    assert order == ["radio", "player", "bot"]


@pytest.mark.regression
@pytest.mark.asyncio
async def test_cancelled_bot_close_still_flushes_usage_counts_and_logs(monkeypatch):
    import asyncio
    from unittest.mock import Mock

    from empiremuse.utils import client

    closing = asyncio.Event()

    async def blocked():
        closing.set()
        await asyncio.Event().wait()

    pool = client.BotPool.__new__(client.BotPool)
    pool.user_bans = pool.heartbeat_task = pool.logs_task = pool.update_watch_task = None
    pool.version_check_task = pool.playlist_icons_task = pool.jukebox_panel = pool.lavalink_instance = None
    pool.helper_watch_tasks = set()
    pool.i18n = Mock()
    pool.get_all_bots = lambda: [SimpleNamespace(is_closed=lambda: False, close=blocked)]
    pool.usage = SimpleNamespace(close=AsyncMock())
    pool.track_counts = SimpleNamespace(aclose=AsyncMock())
    flush = Mock()
    monkeypatch.setattr(client, "flush_logging", flush)
    task = asyncio.create_task(pool.shutdown(0))
    await asyncio.wait_for(closing.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    pool.usage.close.assert_awaited_once()
    pool.track_counts.aclose.assert_awaited_once()
    flush.assert_called_once()


@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [True, False])
async def test_shutdown_keeps_cleanup_and_saves_after_erasure(monkeypatch, blocked):
    import asyncio
    from unittest.mock import Mock
    from empiremuse.utils import client
    from empiremuse.utils.music import covers

    order = []
    pool = client.BotPool.__new__(client.BotPool)
    pool.user_bans = pool.heartbeat_task = pool.logs_task = pool.update_watch_task = None
    pool.version_check_task = pool.playlist_icons_task = pool.jukebox_panel = pool.usage = None
    pool.helper_watch_tasks = set()
    pool.terminating = True
    pool.i18n = pool.lavalink_instance = Mock()
    pool.erasure = SimpleNamespace(drain=AsyncMock(side_effect=lambda: order.append("erase")))
    pool.seal_task = Mock()
    sessions = SimpleNamespace(save_info=AsyncMock(side_effect=lambda p: order.append(p)))
    bot = SimpleNamespace(
        is_closed=lambda: False,
        close=AsyncMock(side_effect=lambda: order.append("bot")),
        music=SimpleNamespace(players={1: "save"}),
        get_cog=lambda name: sessions,
    )
    pool.get_all_bots = lambda: [bot]
    close = AsyncMock()
    monkeypatch.setattr(covers, "close_cover_service", close)
    if blocked:
        pool.panel_sessions = SimpleNamespace(close=asyncio.Event().wait)
        clock = asyncio.get_running_loop().time
        offset = [0]
        monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: clock() + offset[0])
        asyncio.get_running_loop().call_soon(offset.__setitem__, 0, 5)  # vence a etapa, não o teto dos serviços
    else:  # o apagamento em curso ainda usa as sessões do painel: ele vem antes de elas fecharem
        pool.panel_sessions = SimpleNamespace(close=AsyncMock(side_effect=lambda: order.append("panel")))
    await pool.shutdown()
    close.assert_awaited_once()
    pool.seal_task.cancel.assert_called_once()
    pool.lavalink_instance.kill.assert_called_once()
    assert order == ["erase", *([] if blocked else ["panel"]), "save", "bot"]


@pytest.mark.regression
@pytest.mark.asyncio
async def test_services_that_overrun_their_total_leave_the_final_writes_and_the_lavalink_kill(monkeypatch):
    import asyncio
    from unittest.mock import Mock

    from empiremuse.utils import client

    async def stuck(self):
        await asyncio.Event().wait()

    monkeypatch.setattr(client, "CLOSE_SERVICES_S", 0)
    monkeypatch.setattr(client.BotPool, "_close_services", stuck)
    monkeypatch.setattr(client, "flush_logging", Mock())
    pool = client.BotPool.__new__(client.BotPool)
    pool.usage = SimpleNamespace(close=AsyncMock())
    pool.track_counts = SimpleNamespace(aclose=AsyncMock())
    pool.lavalink_instance = Mock()

    await asyncio.wait_for(pool.shutdown(0), timeout=2)

    pool.usage.close.assert_awaited_once()
    pool.track_counts.aclose.assert_awaited_once()
    pool.lavalink_instance.kill.assert_called_once()
