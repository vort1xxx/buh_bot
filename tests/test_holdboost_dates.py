from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import SecretStr

from salesbot.domain import timestamp
from salesbot.integrations.holdboost import HoldboostClient, order_timestamp


@pytest.mark.parametrize(
    "value", ["2026-12-02T00:30:00", "2026-12-02 00:30:00", datetime(2026, 12, 2, 0, 30)]
)
def test_naive_holdboost_date_is_moscow_time(value):
    parsed = order_timestamp(value)
    assert parsed == datetime.fromisoformat("2026-12-01T21:30:00+00:00")
    assert parsed.astimezone(ZoneInfo("Etc/GMT-2")).date() == date(2026, 12, 1)


@pytest.mark.parametrize("value", ["2026-12-02T00:30:00Z", "2026-12-02T00:30:00+02:00"])
def test_explicit_holdboost_timezone_is_preserved(value):
    assert order_timestamp(value) == timestamp(value)


def test_playerok_dates_still_require_timezone():
    with pytest.raises(ValueError, match="без часового пояса"):
        timestamp("2026-12-02T00:30:00")


async def test_holdboost_naive_dates_are_grouped_in_report_timezone(settings):
    items = [
        {"id": "previous-day", "created_at": "2026-12-02 00:30:00", "total_price": "10.25"},
        {"id": "same-day", "created_at": "2026-12-02 01:00:00", "total_price": "20.50"},
        {"id": "explicit-utc", "created_at": "2026-12-02T00:30:00Z", "total_price": "30.75"},
    ]
    payload = {"items": [{**item, "status": "COMPLETED"} for item in items], "total": len(items)}
    client = HoldboostClient(
        settings,
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload)),
            base_url="https://test.local",
        ),
    )
    try:
        async with client.batch():
            previous = await client.collect(date(2026, 12, 1), ZoneInfo("Etc/GMT-2"))
            current = await client.collect(date(2026, 12, 2), ZoneInfo("Etc/GMT-2"))
        assert previous.expense == Decimal("10.25")
        assert previous.completed_count == 1
        assert current.expense == Decimal("51.25")
        assert current.completed_count == 2
    finally:
        await client.close()


async def test_duplicate_orders_compare_moscow_and_explicit_dates_consistently(settings):
    settings.holdboost_api_key = SecretStr("first,second")

    def respond(request):
        first = request.headers["X-API-Key"] == "first"
        order = {
            "id": "same-order",
            "total_price": "25.50",
            "created_at": "2026-12-02 10:00:00" if first else "2026-12-02T07:00:00Z",
            "updated_at": "2026-12-02 10:30:00" if first else "2026-12-02T08:00:00Z",
            "status": "PROCESSING" if first else "COMPLETED",
        }
        return httpx.Response(200, json={"items": [order], "total": 1})

    client = HoldboostClient(
        settings, httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="https://test.local")
    )
    try:
        result = await client.collect(date(2026, 12, 2), ZoneInfo("Etc/GMT-2"))
        assert result.expense == Decimal("25.50")
        assert result.completed_count == 1
    finally:
        await client.close()


@pytest.mark.parametrize("other_status, completed_count", [("PROCESSING", 0), ("COMPLETED", 1)])
@pytest.mark.parametrize("partial_first", [True, False])
async def test_partial_order_dedup_status_tiebreaker(settings, other_status, completed_count, partial_first):
    settings.holdboost_api_key = SecretStr("first,second")

    def respond(request):
        is_first_key = request.headers["X-API-Key"] == "first"
        order = {
            "id": "same-order",
            "total_price": "55.50",
            "created_at": "2026-12-18T10:00:00Z",
            "updated_at": "2026-12-18T11:00:00Z",
            "status": "PARTIAL" if is_first_key == partial_first else other_status,
        }
        return httpx.Response(200, json={"items": [order], "total": 1})

    client = HoldboostClient(
        settings, httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="https://test.local")
    )
    try:
        async with client.batch():
            snapshot = await client._snapshot()
            actual_status = snapshot[("boosts", "same-order")]["status"]
            result = await client.collect(date(2026, 12, 18), ZoneInfo("Etc/GMT-2"))
        assert actual_status == ("COMPLETED" if completed_count else "PARTIAL")
        assert result.expense == Decimal("55.50")
        assert result.completed_count == completed_count
    finally:
        await client.close()
