from datetime import date
from decimal import Decimal
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

from salesbot.domain import HoldboostDay, PlayerokDay
from salesbot.integrations.playerok import PlayerokClient
from salesbot.playerok_audit import audit_history, audit_report
from tests.conftest import transaction

ZONE = ZoneInfo("Etc/GMT-2")
START, END = date(2026, 12, 1), date(2026, 12, 13)


def payout(id="payout", value="-1107", status="CONFIRMED", **kwargs):
    return transaction(id, deal=None, operation="WITHDRAW", value=value, status=status, **kwargs)


def test_payout_is_visible_once_but_does_not_change_sales_revenue(db):
    sale = transaction(value="1107")
    withdrawal = payout(created="2026-12-08T11:52:00Z", completed="2026-12-08T11:52:01Z")
    audit = audit_history([sale, withdrawal, withdrawal], START, END, ZONE)
    assert audit.withdrawals == Decimal("1107.00")
    assert audit.withdrawal_count == 1
    assert audit.days[date(2026, 12, 5)].revenue == Decimal("1107.00")
    assert audit.days[date(2026, 12, 8)].revenue == Decimal("0.00")
    assert audit.first_sale == audit.last_sale == date(2026, 12, 5)
    before = db.export()
    text = audit_report(audit, db, START, END)
    assert "1 107.00 ₽" in text
    assert "1 107.00 ₽" in text
    assert "Без сохранённой выручки: 13" in text
    assert db.export() == before


def test_withdrawals_use_completion_date_and_only_latest_successful_state():
    transactions = [
        payout("pending", status="PENDING"),
        payout("failed", status="FAILED"),
        payout("rolled", status="ROLLED_BACK"),
        payout("updated", status="PENDING"),
        payout("updated", value="250", completed="2026-12-08T10:00:00Z"),
        payout("outside", completed="2026-12-13T22:00:00Z"),
        payout("boundary", value="100", created="2026-11-30T22:00:00Z"),
    ]
    audit = audit_history(transactions, START, END, ZONE)
    assert audit.withdrawal_count == 2
    assert audit.withdrawals == Decimal("350.00")


def test_audit_identifies_stale_and_manually_corrected_revenue(db):
    day = date(2026, 12, 5)
    db.save_sources(day, PlayerokDay(Decimal("1"), 1), HoldboostDay())
    audit = audit_history([transaction(value="1107")], day, day, ZONE)
    assert "Расхождения по дням: 2026-12-05" in audit_report(audit, db, day, day)
    db.override(day, {"revenue": "10"})
    text = audit_report(audit, db, day, day)
    assert "1 097.00 ₽" in text
    assert "Ручная корректировка выручки: 1" in text
    assert "сохраняется при пересборе" in text


def test_audit_reports_missing_day_even_when_sales_totals_match(db):
    day = date(2026, 12, 12)
    db.save_sources(day, PlayerokDay(Decimal("100"), 1), HoldboostDay())
    sale = transaction(created="2026-12-12T10:00:00Z", completed="2026-12-14T01:00:00Z")
    audit = audit_history([sale], day, END, ZONE)
    assert audit.days[day].revenue == Decimal("100")
    text = audit_report(audit, db, day, END)
    assert "Разница API − сохранённое: 0.00 ₽" in text
    assert "Выручка за пропущенные дни по API — 0.00 ₽" in text
    assert "/refresh 2026-12-13" in text
    assert "/backfill" not in text


def test_missing_withdrawal_amount_cannot_produce_a_partial_balance(db):
    unavailable = payout("unknown", value=None)
    audit = audit_history([unavailable, payout("other")], START, END, ZONE)
    assert audit.withdrawal_count == 2
    assert audit.withdrawals is None
    text = audit_report(audit, db, START, END)
    assert "Подтверждённые выплаты (2) — нет данных" in text
    assert "Выплаты и остаток" in text


async def test_audit_reads_fresh_pages_without_borrowing_a_report_snapshot(settings):
    class Account:
        def __init__(self, **kwargs):
            self.value = "100"
            self.calls = []

        def get(self):
            return self

        def get_transactions(self, count=24, after_cursor=None):
            self.calls.append(after_cursor)
            items = [transaction(value=self.value)] if after_cursor is None else [payout()]
            return NS(transactions=items, page_info=NS(has_next_page=after_cursor is None, end_cursor="next"))

    client = PlayerokClient(settings, Account)
    day = date(2026, 12, 5)
    async with client.batch():
        assert (await client.collect(day, ZONE)).revenue == Decimal("100.00")
        client.account.value = "1107"
        audit = await client.audit(day, day, ZONE)
        assert audit.days[day].revenue == Decimal("1107.00")
        assert audit.withdrawals == Decimal("1107.00")
        assert (await client.collect(day, ZONE)).revenue == Decimal("100.00")
    assert client.account.calls == [None, "next", None, "next"]
