import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.health import Health, report, send_recovery

CFG = SimpleNamespace(her_user_id=100, admin_user_id=200, timezone="Asia/Yekaterinburg",
                      monitor_enabled=True)
OWNER = SimpleNamespace(owner_user_id=100, is_enabled=True, monitor_enabled=True,
                        notify_enabled=True)


async def test_first_boot_restart_and_threshold(tmp_path):
    path = tmp_path / "health.sqlite3"
    health = Health(path, CFG)
    assert await health.flush(1000, ready=True) is None
    await health.flush(1030)
    health = Health(path, CFG)
    assert await health.flush(1330, ready=True) is None
    health = Health(path, CFG)
    assert await health.flush(1631, ready=True) == 301
    assert await health.flush(1632, ready=True) is None
    text = await report(health, [OWNER], 100, 1, 1632)
    assert "Перезапусков — 2" in text
    assert "10 мин 1 с" in text


async def test_disconnect_survives_restart_without_double_counting(tmp_path):
    path = tmp_path / "health.sqlite3"
    health = Health(path, CFG)
    await health.flush(1000, ready=True)
    await health.flush(1010, ready=False)
    await health.flush(1100, ready=False)
    health = Health(path, CFG)
    await health.flush(1200)
    assert await health.flush(1400, ready=True) == 390
    text = await report(health, [OWNER], 100, 1, 1400)
    assert "6 мин 30 с" in text
    assert "🟡" in text


async def test_private_events_and_windows(tmp_path):
    health = Health(tmp_path / "health.sqlite3", CFG)
    await health.flush(1000, ready=True)
    event = logging.makeLogRecord(dict(name="src.monitor.capture", levelno=logging.WARNING,
                                       msg="secret", health_user=100, health_kind="notify",
                                       created=1100))
    health.emit(event)
    await health.flush(1200)
    text = await report(health, [OWNER], 100, 7, 90000)
    assert "Уведомления — 1" in text
    assert "secret" not in text
    assert "Уведомления — 0" in await report(health, [OWNER], 100, 1, 90000)
    assert "Уведомления — 0" in await report(health, [], 200, 7, 90000)


async def test_recovery_isolated_per_user():
    bot = AsyncMock()
    bot.send_message.side_effect = [RuntimeError(), None]
    await send_recovery(bot, CFG, 360)
    assert bot.send_message.await_count == 2


async def test_polling_recovers_once_and_first_run_is_silent(tmp_path, monkeypatch):
    from aiogram.methods import GetUpdates
    import pytest
    from src import health as module

    health = Health(tmp_path / "health.sqlite3", CFG)
    bot = AsyncMock()
    request = AsyncMock(side_effect=[[], RuntimeError(), RuntimeError(), [], []])
    clock = SimpleNamespace(time=lambda: 1000, monotonic=lambda: 1000)
    monkeypatch.setattr(module, "time", clock)
    await health.tick(bot)
    await health.polling(request, bot, GetUpdates())
    bot.send_message.assert_not_called()
    for _ in range(2):
        with pytest.raises(RuntimeError):
            await health.polling(request, bot, GetUpdates())
    clock.time = lambda: 1301
    for _ in range(2):
        await health.polling(request, bot, GetUpdates())
    assert bot.send_message.await_count == 2
    assert "связь с Telegram" in await report(health, [OWNER], 100, 1, 1301)


async def test_private_command_and_periods(tmp_path):
    from aiogram import Bot, Dispatcher
    from aiogram.types import Update
    from src.handlers_health import router

    health = Health(tmp_path / "health.sqlite3", CFG)
    dp = Dispatcher()
    dp.include_router(router)
    bot = Bot("100:fake", session=AsyncMock())
    deps = SimpleNamespace(cfg=CFG, cal_outage=False, bot=bot)
    monitor = SimpleNamespace(store=AsyncMock())
    monitor.store.list_owners.return_value = [OWNER]
    bot.session.return_value = []
    for uid in (300, 100, 200):
        user = dict(id=uid, first_name="test", is_bot=False)
        msg = {"message_id": 1, "date": 1700000000, "from": user,
               "chat": {"id": uid, "type": "private"}, "text": "/errors"}
        await dp.feed_update(bot, Update(update_id=1, message=msg),
                             deps=deps, monitor=monitor, health=health)
        if uid == 300:
            bot.session.assert_not_called()
            continue
        calls = bot.session.await_args_list
        assert calls[0].args[1].chat_id == uid
        assert "24 часа" in calls[0].args[1].text
        assert calls[-1].args[1].scope.chat_id == uid
        for period in (7, 30):
            cb = {"id": "test", "from": user, "message": msg,
                  "chat_instance": "abc", "data": f"health:{period}"}
            await dp.feed_update(bot, Update(update_id=2, callback_query=cb),
                                 deps=deps, monitor=monitor, health=health)
            assert f"{period} дней" in bot.session.await_args.args[1].text
        bot.session.reset_mock()


async def test_real_capture_errors_are_scoped(tmp_path):
    from src.monitor import capture

    health = Health(tmp_path / "health.sqlite3", CFG)
    logger = logging.getLogger(capture.__name__)
    logger.addHandler(health.handler)
    try:
        owner = SimpleNamespace(id=1, owner_user_id=100, is_enabled=True, monitor_enabled=True,
                                mirror_to_admin=False, notify_enabled=True)
        deps = SimpleNamespace(bot=AsyncMock(), store=AsyncMock(), cfg=CFG)
        deps.store.get_owner.return_value = owner
        deps.store.get_messages.side_effect = RuntimeError("private")
        event = SimpleNamespace(chat=SimpleNamespace(id=500), message_ids=[10],
                                business_connection_id="test")
        await capture.on_deleted_business_messages(event, deps, None)
        deps.bot.send_message.side_effect = RuntimeError("private")
        await capture.notify_owner(deps, owner, "text")
        assert [(kind, uid) for _, kind, uid in health.pending] == [
            ("delete", 100), ("notify", 100)]
    finally:
        logger.removeHandler(health.handler)


async def test_repeats_wait_for_polling_and_callback_backlog(tmp_path, monkeypatch):
    from aiogram.methods import GetUpdates
    from src import health as module
    import pytest

    health = Health(tmp_path / "health.sqlite3", CFG)
    clock = SimpleNamespace(time=lambda: 1000, monotonic=lambda: 1000)
    monkeypatch.setattr(module, "time", clock)
    request = AsyncMock(side_effect=[[], RuntimeError(), [1, 2], []])
    bot = AsyncMock()
    assert not health.can_repeat()
    await health.polling(request, bot, GetUpdates())
    clock.monotonic = lambda: 1040
    assert health.can_repeat()
    with pytest.raises(RuntimeError):
        await health.polling(request, bot, GetUpdates())
    assert not health.can_repeat()
    await health.polling(request, bot, GetUpdates(limit=2))
    clock.monotonic = lambda: 1100
    assert not health.can_repeat()
    await health.polling(request, bot, GetUpdates())
    assert not health.can_repeat()
    clock.monotonic = lambda: 1131
    assert health.can_repeat()
