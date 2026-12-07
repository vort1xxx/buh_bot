from datetime import date, datetime
from decimal import Decimal
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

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
