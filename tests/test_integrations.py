from datetime import date
from decimal import Decimal
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import httpx
import pytest

from salesbot.integrations.holdboost import HoldboostClient
from salesbot.integrations.playerok import PlayerokClient
from tests.conftest import transaction

DAY = date(2026, 12, 5)
ZONE = ZoneInfo("Etc/GMT-2")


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

        def get_deal(self, deal_id):
            return NS(item=NS(id="product", name="Product"))

    client = PlayerokClient(settings, Account)
    result = await client.collect(DAY, ZONE)
    assert result.operation_count == 1
    assert result.revenue == Decimal("94.00")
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
