import asyncio
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import SecretStr

from salesbot.domain import HoldboostDay, PlayerokDay, Product
from salesbot.integrations.holdboost import HoldboostClient, HoldboostResponseError
from salesbot.integrations.playerok import PlayerokClient
from salesbot.service import AnalyticsService
from tests.conftest import transaction

DAY = date(2026, 12, 5)
ZONE = ZoneInfo("Etc/GMT-2")


class Account:
    def __init__(self, **kwargs):
        self.requests = 0
        self.deals = 0

    def get(self):
        return self

    def get_transactions(self, **kwargs):
        self.requests += 1
        return NS(
            transactions=[transaction(value=str(self.requests * 100))],
            page_info=NS(has_next_page=False, end_cursor=None),
        )

    def get_deal(self, deal_id):
        self.deals += 1
        return NS(item=NS(id="product", name="Product"))


async def test_playerok_week_uses_one_history_snapshot_and_no_product_requests(settings):
    client = PlayerokClient(settings, Account)
    async with client.batch():
        rows = [await client.collect(DAY + timedelta(days=i), ZONE) for i in range(7)]
    assert client.account.requests == 1
    assert client.account.deals == 0
    assert rows[0].revenue == Decimal("100")
    assert rows[0].products is None
    await client.collect(DAY, ZONE)
    assert client.account.requests == 2  # A later /refresh does not reuse stale orders.
    detailed = await client.collect_products(DAY, ZONE)
    assert client.account.deals == 1
    assert detailed.products[0].name == "Product"
    assert client._batch.get() is None


async def test_an_independent_report_does_not_borrow_another_tasks_snapshot(settings):
    client = PlayerokClient(settings, Account)
    gate = asyncio.Event()

    async def independent():
        await gate.wait()
        return await client.collect(DAY, ZONE)

    manual = asyncio.create_task(independent())
    async with client.batch():
        first = await client.collect(DAY, ZONE)
        gate.set()
        fresh = await manual
        same_batch = await client.collect(DAY, ZONE)
    assert first.revenue == same_batch.revenue == Decimal("100")
    assert fresh.revenue == Decimal("200")
    assert client.account.requests == 2


async def test_playerok_and_holdboost_are_fetched_concurrently(settings, db):
    started_p, started_h = asyncio.Event(), asyncio.Event()

    async def playerok(*args):
        started_p.set()
        await started_h.wait()
        return PlayerokDay()

    async def holdboost(*args):
        started_h.set()
        await started_p.wait()
        return HoldboostDay()

    service = AnalyticsService(settings, db, NS(collect=playerok), NS(collect=holdboost), AsyncMock())
    await asyncio.wait_for(service.collect(DAY), timeout=2)
    assert db.get(DAY)["sync_status"] == "ok"


async def test_multiple_holdboost_keys_share_week_snapshot_and_deduplicate_ids(settings):
    settings.holdboost_api_key = SecretStr("key-one, key-two, key-one")
    requests = []

    def respond(request):
        key = request.headers["X-API-Key"]
        requests.append(key)
        common = {
            "id": "common",
            "status": "COMPLETED",
            "total_price": "10.25",
            "created_at": "2026-12-05T10:00:00Z",
        }
        own = {**common, "id": key, "total_price": "20.10"}
        return httpx.Response(200, json={"items": [common, own], "total": 2})

    client = HoldboostClient(
        settings, httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="https://test.local")
    )
    try:
        async with client.batch():
            first = await client.collect(DAY, ZONE)
            for i in range(1, 7):
                await client.collect(DAY + timedelta(days=i), ZONE)
        assert requests == ["key-one", "key-two"]
        assert first.expense == Decimal("50.45")
        assert first.completed_count == 3
        await client.collect(DAY, ZONE)
        assert len(requests) == 4
    finally:
        await client.close()


async def test_one_inaccessible_holdboost_key_never_becomes_partial_success(settings):
    settings.holdboost_api_key = SecretStr("good,bad")

    def respond(request):
        return (
            httpx.Response(401)
            if request.headers["X-API-Key"] == "bad"
            else httpx.Response(200, json={"items": [], "total": 0})
        )

    client = HoldboostClient(
        settings, httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="https://test.local")
    )
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await client.collect(DAY, ZONE)
    finally:
        await client.close()


async def test_conflicting_order_price_between_keys_is_rejected(settings):
    settings.holdboost_api_key = SecretStr("one,two")

    def respond(request):
        price = "10" if request.headers["X-API-Key"] == "one" else "20"
        item = {
            "id": "same",
            "status": "COMPLETED",
            "created_at": "2026-12-05T10:00:00Z",
            "total_price": price,
        }
        return httpx.Response(200, json={"items": [item], "total": 1})

    client = HoldboostClient(
        settings, httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="https://test.local")
    )
    try:
        with pytest.raises(HoldboostResponseError, match="разные дату или стоимость"):
            await client.collect(DAY, ZONE)
    finally:
        await client.close()


async def test_product_refresh_does_not_change_saved_financial_totals(settings, db):
    db.save_sources(DAY, PlayerokDay(Decimal("94"), 1), HoldboostDay())
    playerok = AsyncMock()
    playerok.collect_products.return_value = PlayerokDay(
        Decimal("999"), 99, products=[Product("id", "Product", 99, Decimal("999"))]
    )
    service = AnalyticsService(settings, db, playerok, AsyncMock(), AsyncMock())
    assert await service.refresh_products(DAY, DAY)
    assert db.get(DAY)["revenue"] == 9400
    assert db.get(DAY)["operation_count"] == 1
    assert db.products(DAY, DAY)[0]["name"] == "Product"
