from datetime import date
from decimal import Decimal
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

from salesbot.domain import HoldboostDay, PlayerokBalance, PlayerokDay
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
    assert audit.days[date(2026, 12, 5)].revenue == Decimal("1040.58")
    assert audit.days[date(2026, 12, 8)].revenue == Decimal("0.00")
    assert audit.first_sale == audit.last_sale == date(2026, 12, 5)
    before = db.export()
    text = audit_report(audit, db, START, END)
    assert "1 040.58 ₽" in text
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
    assert "1 030.58 ₽" in text
    assert "Ручная корректировка выручки: 1" in text
    assert "сохраняется при пересборе" in text


def test_audit_reports_missing_day_even_when_sales_totals_match(db):
    day = date(2026, 12, 12)
    db.save_sources(day, PlayerokDay(Decimal("94"), 1), HoldboostDay())
    sale = transaction(created="2026-12-12T10:00:00Z", completed="2026-12-14T01:00:00Z")
    audit = audit_history([sale], day, END, ZONE)
    assert audit.days[day].revenue == Decimal("94")
    text = audit_report(audit, db, day, END)
    assert "Разница API − сохранённое: 0.00 ₽" in text
    assert "Выручка за пропущенные дни по API — 0.00 ₽" in text
    assert "/refresh 2026-12-13" in text
    assert "/backfill" not in text


def test_missing_withdrawal_amount_cannot_produce_a_partial_balance(db):
    unavailable = payout("unknown", value=None)
    audit = audit_history([unavailable, payout("other")], START, END, ZONE)
    audit.balance = PlayerokBalance(Decimal("3000"), audit.withdrawals)
    assert audit.withdrawal_count == 2
    assert audit.withdrawals is None
    text = audit_report(audit, db, START, END)
    assert "Подтверждённые выплаты (2) — нет данных" in text
    assert "Нет суммы выплат" in text


async def test_stats_read_only_payout_pages_and_reuse_a_backfill_snapshot(settings):
    class Account:
        def __init__(self, **kwargs):
            self.calls = []

        def get(self):
            self.profile = NS(balance=NS(value="3000.25"))
            return self

        def get_transactions(self, count, after_cursor=None, operation=None):
            self.calls.append((operation.name if operation else None, after_cursor))
            first = payout("one", value="-200", completed="2026-12-01T10:00:00Z")
            second = payout("two", value="300")
            cancelled = payout("cancelled", status="ROLLED_BACK")
            previous = payout("earlier", created="2026-11-30T21:59:59Z")
            if operation is None:
                items = [transaction(), first, second, cancelled, previous]
            elif after_cursor is None:
                items = [first, cancelled]
            else:
                items = [first, second, previous]
            return NS(
                transactions=items,
                page_info=NS(has_next_page=operation is not None and after_cursor is None, end_cursor="next"),
            )

    client = PlayerokClient(settings, Account)
    expected = PlayerokBalance(Decimal("3000.25"), Decimal("500"))
    assert await client.balance_and_payouts(START, END, ZONE) == expected
    assert client.account.calls == [("WITHDRAW", None), ("WITHDRAW", "next")]
    async with client.batch():
        await client.collect(START, ZONE)
        assert await client.balance_and_payouts(START, END, ZONE) == expected
    assert client.account.calls[2:] == [(None, None)]


async def test_current_balance_plus_withdrawals_uses_fresh_profile_and_does_not_change_past_reports(
    settings, db
):
    class Account:
        profile = NS(balance=NS(value="9500"))
        online = True

        def get(self):
            if not self.online:
                raise RuntimeError("unavailable")
            self.profile = NS(balance=NS(value="3000.25"))
            return self

        def get_transactions(self, **kwargs):
            withdrawal = payout(value="-500")
            return NS(
                transactions=[withdrawal, withdrawal],
                page_info=NS(has_next_page=False, end_cursor=None),
            )

    client = PlayerokClient(settings)
    client.account = Account()
    current = await client.audit(START, END, ZONE, include_balance=True)
    text = audit_report(current, db, START, END)
    assert "3 000.25 ₽" in text
    assert "Выручка: 3 500.25 ₽" in text
    assert "9 500" not in text
    assert current.days[date(2026, 12, 5)].revenue == Decimal("0")
    historical = await client.audit(START, END, ZONE)
    assert historical.balance is None
    client.account.online = False
    unavailable = await client.audit(START, END, ZONE, include_balance=True)
    assert unavailable.balance.current is None
    assert "Остаток на Playerok недоступен" in audit_report(unavailable, db, START, END)
    assert unavailable.withdrawals == Decimal("500")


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
        assert (await client.collect(day, ZONE)).revenue == Decimal("94.00")
        client.account.value = "1107"
        audit = await client.audit(day, day, ZONE)
        assert audit.days[day].revenue == Decimal("1040.58")
        assert audit.withdrawals == Decimal("1107.00")
        assert (await client.collect(day, ZONE)).revenue == Decimal("94.00")
    assert client.account.calls == [None, "next", None, "next"]
