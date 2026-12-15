from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from salesbot.domain import HoldboostDay
from salesbot.integrations.holdboost import HoldboostClient
from salesbot.integrations.playerok import PlayerokClient
from salesbot.reports import period_report
from salesbot.service import AnalyticsService
from tests.conftest import transaction

DAY = date(2026, 12, 5)
ZONE = ZoneInfo("Etc/GMT-2")


@pytest.mark.parametrize("withdrawn_value", ["940", "-940"])
async def test_sales_revenue_and_profit_remain_after_withdrawal(settings, db, withdrawn_value):
    class Account:
        withdrawn = False

        def __init__(self, **kwargs):
            pass

        def get(self):
            return self

        def get_transactions(self, count=24, after_cursor=None):
            if after_cursor is None:
                items = [
                    transaction(value="1000"),
                    transaction("promotion", operation="ITEM_PREMIUM_PRIORITY", value="-10"),
                ]
            else:
                assert after_cursor == "withdrawal-page"
                items = [
                    transaction(
                        "withdrawal",
                        deal=None,
                        operation="WITHDRAW",
                        value=withdrawn_value,
                        created="2026-12-06T08:00:00Z",
                        completed="2026-12-06T09:00:00Z",
                    )
                ]
            has_next = self.withdrawn and after_cursor is None
            return NS(transactions=items, page_info=NS(has_next_page=has_next, end_cursor="withdrawal-page"))

    playerok = PlayerokClient(settings, Account)
    holdboost = AsyncMock()
    holdboost.collect.return_value = HoldboostDay(Decimal("20"), 1)
    service = AnalyticsService(settings, db, playerok, holdboost, AsyncMock())
    db.add_expense(DAY, "реклама", "5", "")
    await service.collect(DAY)
    end = DAY + timedelta(days=1)
    before_withdrawal = period_report(db, DAY, end)
    playerok.account.withdrawn = True
    await service.collect(DAY, force=True)
    holdboost.collect.return_value = HoldboostDay()
    await service.collect(end, force=True)

    assert db.get(DAY)["revenue"] == 100000
    assert db.get(DAY)["net_profit"] == 96500
    assert db.get(DAY)["operation_count"] == 1
    assert db.get(end)["revenue"] == 0
    assert db.get(end)["net_profit"] == 0
    assert period_report(db, DAY, end) == before_withdrawal


async def test_holdboost_pagination_deduplication_and_decimal_json(settings):
    offsets = []
    item = {"id": "a", "status": "COMPLETED", "total_price": 12.34, "created_at": "2026-12-04T22:00:00Z"}

    def respond(request):
        offset = int(request.url.params["offset"])
        offsets.append(offset)
        return (
            httpx.Response(200, json={"items": [item], "total": 2})
            if offset == 0
            else httpx.Response(200, json={"items": [{**item, "id": "b"}], "total": 2})
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="https://test.local")
    client = HoldboostClient(settings, http)
    result = await client.collect(DAY, ZONE)
    assert offsets == [0, 1]
    assert result.expense == Decimal("24.68")
    assert result.completed_count == 2
    await client.close()


@pytest.mark.parametrize("status", [401, 429, 500])
async def test_holdboost_http_errors_not_silently_zero(settings, status):
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(status)), base_url="https://test.local"
    )
    client = HoldboostClient(settings, http)
    with pytest.raises(httpx.HTTPStatusError):
        await client.collect(DAY, ZONE)
    await client.close()


async def test_holdboost_failed_order_requires_manual_refund_confirmation(settings):
    page = {
        "items": [{"id": "a", "status": "FAILED", "total_price": 99, "created_at": "2026-12-05T10:00:00Z"}],
        "total": 1,
    }
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=page)), base_url="https://test.local"
    )
    client = HoldboostClient(settings, http)
    with pytest.raises(ValueError, match="FAILED"):
        await client.collect(DAY, ZONE)
    await client.close()


async def test_holdboost_members_fetches_details(settings):
    settings.holdboost_services = "members"
    paths = []

    def respond(request):
        paths.append(request.url.path)
        payload = (
            {"items": [{"id": "m"}], "total": 1}
            if request.url.path.endswith("/orders")
            else {
                "id": "m",
                "status": "completed",
                "total_price": "25.55",
                "created_at": "2026-12-05T10:00:00Z",
            }
        )
        return httpx.Response(200, json=payload)

    client = HoldboostClient(
        settings, httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="https://test.local")
    )
    result = await client.collect(DAY, ZONE)
    assert result.expense == Decimal("25.55")
    assert len(paths) == 2
    await client.close()


async def test_playerok_real_method_signatures_and_page_iteration(settings):
    class Account:
        def __init__(self, **kwargs):
            self.calls = []

        def get(self):
            return self

        def get_transactions(self, count=24, after_cursor=None):
            self.calls.append(after_cursor)
            return NS(
                transactions=[transaction("a" if after_cursor is None else "b", "same")],
                page_info=NS(has_next_page=after_cursor is None, end_cursor="next"),
            )

    client = PlayerokClient(settings, Account)
    result = await client.collect(DAY, ZONE)
    assert result.operation_count == 1
    assert result.revenue == Decimal("100.00")
    assert client.account.calls == [None, "next"]


async def test_playerok_repeated_cursor_fails_instead_of_partial_totals(settings):
    account = NS(
        get_transactions=lambda **kw: NS(
            transactions=[transaction()], page_info=NS(has_next_page=True, end_cursor="same")
        )
    )
    client = PlayerokClient(settings)
    client.account = account
    with pytest.raises(ValueError, match="пагинация"):
        await client.collect(DAY, ZONE)


async def test_playerok_startup_probe_reads_one_transaction_and_uses_selected_proxy(settings):
    settings.playerok_proxy = type(settings.playerok_proxy)("http://user:pass@192.0.2.10:8080")

    class Account:
        def __init__(self, **kwargs):
            assert kwargs["proxy"] == "http://user:pass@192.0.2.10:8080"
            self.cookies = {"access": "new", "refresh": "updated"}

        def get(self):
            return self

        def get_transactions(self, **kwargs):
            assert kwargs == {"count": 1}
            return NS(transactions=[])

    result = await PlayerokClient(settings, Account).check_connection()
    assert result == {"access": "new", "refresh": "updated"}


async def test_playerok_balance_uses_frozen_wallet_field_and_latest_pending_sales(settings):
    class Account:
        profile = None
        calls = 0

        def __init__(self, **kwargs):
            self.cursors = []

        def get(self):
            self.calls += 1
            self.profile = NS(balance=NS(available="24.12", frozen="5.05", pending_income=str(self.calls)))
            return self

        def get_transactions(self, *, count, after_cursor, operation, status):
            assert count == 24 and operation.name == "SELL" and status.name == "PENDING"
            self.cursors.append(after_cursor)
            if after_cursor is None:
                rows = [
                    transaction("open", deal="pending", status="PENDING", value="12.25"),
                    transaction("later", deal="done", status="PROCESSING", value="200"),
                    transaction("old-refund", deal="refund", status="PENDING", value="300"),
                    transaction("old-confirm", deal="confirm", status="PENDING", value="500"),
                ]
            else:
                rows = [
                    transaction("open", deal="pending", status="PENDING", value="12.25"),
                    transaction("older", deal="done", status="PENDING", value="200"),
                    transaction("refund", deal="refund", status="ROLLED_BACK", value="300"),
                    transaction("final", deal="confirm", status="CONFIRMED", value="500"),
                    transaction("payout", operation="WITHDRAW", status="PENDING", value="800"),
                    transaction("open2", deal="pending2", status="PENDING", value=str(self.calls)),
                ]
            return NS(transactions=rows, page_info=NS(has_next_page=after_cursor is None, end_cursor="next"))

    client = PlayerokClient(settings, Account)
    assert await client.balance() == (2412, 100, 1325)
    assert await client.balance() == (2412, 200, 1425)
    assert client.account.cursors == [None, "next", None, "next"]


@pytest.mark.parametrize("balance", [None, NS(frozen=0), NS(pending_income=0), NS(available=0, pending_income="NaN")])
async def test_playerok_balance_rejects_missing_or_invalid_amounts(settings, balance):
    client = PlayerokClient(settings)
    account = NS(profile=NS(balance=NS(frozen=1, pending_income=2)))

    def refresh():
        if balance is not None:
            account.profile = NS(balance=balance)
        return account

    account.get = refresh
    account.get_transactions = lambda **kwargs: NS(transactions=[], page_info=NS(has_next_page=False))
    client.account = account
    with pytest.raises(ValueError):
        await client.balance()


async def test_playerok_balance_rejects_incomplete_sales_history(settings):
    account = NS()

    def refresh():
        account.profile = NS(balance=NS(available=1, pending_income=10))
        return account

    account.get = refresh
    account.get_transactions = lambda **kwargs: NS(
        transactions=[transaction(status="PENDING")],
        page_info=NS(has_next_page=True, end_cursor="same"),
    )
    client = PlayerokClient(settings)
    client.account = account
    with pytest.raises(ValueError, match="пагинация"):
        await client.balance()
