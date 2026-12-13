import asyncio
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from salesbot.domain import HoldboostDay, PlayerokDay
from salesbot.service import AnalyticsService

DAY = date(2026, 12, 5)
ZONE = ZoneInfo("Etc/GMT-2")


def make_service(settings, db, playerok=None, holdboost=None):
    p = AsyncMock()
    p.collect.return_value = playerok or PlayerokDay()
    h = AsyncMock()
    h.collect.return_value = holdboost or HoldboostDay()
    send = AsyncMock()
    return AnalyticsService(settings, db, p, h, send), p, h, send


async def test_upgrade_preserves_overrides_and_retries_missing_history(settings, db):
    service, playerok, _, _ = make_service(settings, db)
    db.save_sources(DAY, PlayerokDay(Decimal("94"), 1), HoldboostDay())
    db.override(DAY, {"revenue": "88"})
    playerok.collect_days.return_value = {DAY: PlayerokDay()}
    assert await service.refresh_sales() is None
    assert not db.setting("playerok_sale_amounts")
    playerok.collect_days.return_value = {DAY: PlayerokDay(Decimal("100"), 1)}
    await service.refresh_sales()
    assert db.get(DAY)["revenue"] == 8800
    db.clear_overrides(DAY)
    assert db.get(DAY)["revenue"] == 10000
    playerok.collect_days.reset_mock()
    await service.refresh_sales()
    playerok.collect_days.assert_not_awaited()


async def test_zero_day_is_saved_without_telegram_report(settings, db):
    service, p, h, send = make_service(settings, db)
    await service.collect(DAY, automatic=True)
    assert db.get(DAY)["net_profit"] == 0
    send.assert_not_awaited()


async def test_negative_revenue_sends_once_and_repeat_collection_is_idempotent(settings, db):
    service, p, h, send = make_service(settings, db, PlayerokDay(Decimal("-94"), 1))
    await service.collect(DAY, automatic=True)
    await service.collect(DAY, automatic=True)
    assert send.await_count == 1
    assert "-94.00" in send.call_args.args[0]
    assert db.get(DAY)["notified_at"]
    assert len(db.rows(DAY, DAY)) == 1


async def test_five_attempts_then_alert_and_manual_recovery(settings, db):
    service, p, h, send = make_service(settings, db)
    p.collect.side_effect = RuntimeError("API unavailable")
    row = await service.collect(DAY, automatic=True)
    assert p.collect.await_count == 5
    assert h.collect.await_count == 1
    assert row["sync_status"] == "partial"
    assert row["revenue"] is None
    assert row["net_profit"] is None
    assert len(db.errors()) == 5
    assert send.await_count == 1
    assert "/fix 2026-12-05" in send.call_args.args[0]
    assert send.call_args.kwargs["admin"] is True
    db.override(DAY, {"revenue": "20", "operation_count": "1", "playerok_expense": "5"})
    await service.deliver(DAY)
    assert db.get(DAY)["net_profit"] == 1500
    assert send.await_count == 2


async def test_skip_and_force_are_explicit(settings, db):
    settings.duplicate_mode = "skip"
    service, p, h, send = make_service(settings, db)
    await service.collect(DAY)
    await service.collect(DAY)
    assert p.collect.await_count == 1
    await service.collect(DAY, force=True)
    assert p.collect.await_count == 2


async def test_calendar_schedule_before_noon_then_finalizes_intraday_row(settings, db):
    settings.duplicate_mode = "skip"
    db.save_sources(DAY, PlayerokDay(Decimal("5"), 1), HoldboostDay())
    service, p, h, send = make_service(settings, db, PlayerokDay(Decimal("94"), 1))
    await service.scheduled(datetime(2026, 12, 6, 11, 59, tzinfo=ZONE))
    p.collect.assert_not_awaited()
    await service.scheduled(datetime(2026, 12, 6, 12, 0, tzinfo=ZONE))
    assert p.collect.await_count == 1
    assert db.get(DAY)["revenue"] == 9400
    await service.scheduled(datetime(2026, 12, 6, 12, 5, tzinfo=ZONE))
    assert p.collect.await_count == 1
    assert send.await_count == 1


async def test_catchup_includes_zero_dates_after_restart(settings, db):
    settings.initial_date = date(2026, 12, 3)
    service, p, h, send = make_service(settings, db)
    await service.scheduled(datetime(2026, 12, 6, 13, 0, tzinfo=ZONE))
    assert [row["day"] for row in db.rows(date(2026, 12, 3), DAY)] == [
        "2026-12-03",
        "2026-12-04",
        "2026-12-05",
    ]
    assert p.collect.await_count == 3
    send.assert_not_awaited()


async def test_delivery_failure_remains_retryable_without_recollecting(settings, db):
    service, p, h, send = make_service(settings, db, PlayerokDay(Decimal("94"), 1))
    send.side_effect = RuntimeError("Telegram offline")
    await service.scheduled(datetime(2026, 12, 6, 12, 0, tzinfo=ZONE))
    assert db.get(DAY)["notified_at"] is None
    send.side_effect = None
    await service.scheduled(datetime(2026, 12, 6, 12, 5, tzinfo=ZONE))
    assert db.get(DAY)["notified_at"]
    assert p.collect.await_count == 1


async def test_failed_day_not_retried_every_five_minutes(settings, db):
    service, p, h, send = make_service(settings, db)
    p.collect.side_effect = RuntimeError("offline")
    await service.scheduled(datetime(2026, 12, 6, 12, 0, tzinfo=ZONE))
    await service.scheduled(datetime(2026, 12, 6, 12, 5, tzinfo=ZONE))
    assert p.collect.await_count == 5


async def test_failed_refresh_does_not_send_stale_values_as_success(settings, db):
    db.save_sources(DAY, PlayerokDay(Decimal("10"), 1), HoldboostDay())
    service, p, h, send = make_service(settings, db)
    p.collect.side_effect = RuntimeError("offline")
    await service.collect(DAY, automatic=True)
    assert send.await_count == 1  # Failure alert only; no stale daily report.
    assert db.get(DAY)["sync_status"] == "partial"
    assert db.get(DAY)["revenue"] == 1000
    assert db.get(DAY)["notified_at"] is None


async def test_startup_collects_previous_seven_complete_days_before_noon_and_sends_one_summary(settings, db):
    settings.initial_date = None
    service, p, h, send = make_service(settings, db, PlayerokDay(Decimal("94"), 1))
    now = datetime(2026, 12, 7, 8, 0, tzinfo=ZONE)
    await service.startup(now)
    expected = [date(2026, 11, 30) + timedelta(days=i) for i in range(7)]
    assert [call.args[0] for call in p.collect.await_args_list] == expected
    assert [row["day"] for row in db.rows(expected[0], expected[-1])] == list(map(str, expected))
    assert db.get(now.date()) is None
    assert send.await_count == 1
    report = send.call_args.args[0]
    assert "30.11.2026 — 06.12.2026" in report
    assert "658.00" in report
    assert db.setting("startup_history")["reported"] is True
    assert all(db.get(day)["notified_at"] for day in expected)


async def test_startup_zero_week_is_saved_without_sending(settings, db):
    settings.initial_date = None
    service, p, h, send = make_service(settings, db)
    await service.startup(datetime(2026, 12, 7, 8, 0, tzinfo=ZONE))
    assert p.collect.await_count == 7
    assert len(db.rows(date(2026, 11, 30), date(2026, 12, 6))) == 7
    assert db.setting("startup_history")["reported"] is True
    send.assert_not_awaited()


async def test_restart_does_not_repeat_completed_bootstrap(settings, db):
    settings.initial_date = None
    service, p, h, send = make_service(settings, db, PlayerokDay(Decimal("94"), 1))
    await service.startup(datetime(2026, 12, 7, 8, 0, tzinfo=ZONE))
    restarted, new_p, new_h, new_send = make_service(settings, db)
    await restarted.startup(datetime(2026, 12, 8, 8, 0, tzinfo=ZONE))
    new_p.collect.assert_not_awaited()
    new_send.assert_not_awaited()
    assert db.setting("startup_history")["end"] == "2026-12-06"


async def test_upgrade_extends_old_saved_initial_date_to_include_previous_week(settings, db):
    settings.initial_date = None
    db.set_setting("initial_date", "2026-12-06")
    service, p, h, send = make_service(settings, db)
    await service.startup(datetime(2026, 12, 7, 8, 0, tzinfo=ZONE))
    assert db.setting("initial_date") == "2026-11-30"
    assert p.collect.await_count == 7


async def test_explicit_initial_date_is_respected_during_bootstrap(settings, db):
    settings.initial_date = date(2026, 12, 5)
    service, p, h, send = make_service(settings, db)
    await service.startup(datetime(2026, 12, 7, 8, 0, tzinfo=ZONE))
    assert [call.args[0] for call in p.collect.await_args_list] == [date(2026, 12, 5), date(2026, 12, 6)]


async def test_bootstrap_resumes_in_batches_and_summary_delivery_is_retryable(settings, db):
    settings.initial_date = None
    settings.catchup_batch = 2
    service, p, h, send = make_service(settings, db, PlayerokDay(Decimal("94"), 1))
    now = datetime(2026, 12, 7, 8, 0, tzinfo=ZONE)
    await service.startup(now)
    send.assert_not_awaited()
    await service.scheduled(now)
    await service.scheduled(now)
    send.assert_not_awaited()
    send.side_effect = RuntimeError("Telegram offline")
    await service.scheduled(now)
    assert p.collect.await_count == 7
    assert db.setting("startup_history")["reported"] is False
    send.side_effect = None
    await service.scheduled(now)
    assert p.collect.await_count == 7
    assert send.await_count == 2
    assert db.setting("startup_history")["reported"] is True


async def test_daily_noon_schedule_continues_after_bootstrap(settings, db):
    settings.initial_date = None
    service, p, h, send = make_service(settings, db, PlayerokDay(Decimal("94"), 1))
    await service.startup(datetime(2026, 12, 7, 8, 0, tzinfo=ZONE))
    await service.scheduled(datetime(2026, 12, 8, 11, 59, tzinfo=ZONE))
    assert p.collect.await_count == 7
    await service.scheduled(datetime(2026, 12, 8, 12, 0, tzinfo=ZONE))
    assert p.collect.await_count == 8
    assert p.collect.call_args.args[0] == date(2026, 12, 7)
    assert send.await_count == 2


async def test_interrupted_bootstrap_can_resume_on_same_day(settings, db):
    settings.initial_date = None
    service, p, h, send = make_service(settings, db)
    started = asyncio.Event()

    async def interrupted(*args):
        started.set()
        await asyncio.Event().wait()

    p.collect.side_effect = interrupted
    now = datetime(2026, 12, 7, 8, 0, tzinfo=ZONE)
    task = asyncio.create_task(service.startup(now))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    restarted, new_p, new_h, new_send = make_service(settings, db)
    await restarted.startup(now)
    assert new_p.collect.await_count == 7
    assert db.setting("startup_history")["reported"] is True
