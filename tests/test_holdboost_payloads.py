from datetime import date
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
import pytest

from salesbot.integrations.holdboost import (
    HoldboostClient,
    HoldboostResponseError,
    order_page,
    unwrap_response,
)


@pytest.mark.parametrize(
    "envelope",
    [
        lambda page: page,
        lambda page: {"success": True, "data": page},
        lambda page: {"ok": True, "result": page},
        lambda page: {"data": page["items"], "total": page["total"]},
        lambda page: {"data": {"items": page["items"]}, "total": page["total"]},
    ],
)
async def test_wrapped_orders_keep_decimal_amounts_and_full_pagination(settings, envelope):
    offsets = []

    def respond(request):
        offset = int(request.url.params["offset"])
        offsets.append(offset)
        item = {
            "id": str(offset),
            "status": "COMPLETED",
            "total_price": 12.34,
            "created_at": "2026-12-05T10:00:00Z",
        }
        return httpx.Response(200, json=envelope({"items": [item], "total": 2}))

    client = HoldboostClient(
        settings, httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="https://test.local")
    )
    try:
        result = await client.collect(date(2026, 12, 5), ZoneInfo("Etc/GMT-2"))
    finally:
        await client.close()
    assert offsets == [0, 1]
    assert result.expense == Decimal("24.68")
    assert result.completed_count == 2


@pytest.mark.parametrize(
    "payload",
    [
        {"success": False, "data": {"items": [], "total": 0}},
        {"success": True, "data": {"error": {"message": "private-key-must-not-print"}}},
        {"error": "private-key-must-not-print", "items": [], "total": 0},
    ],
)
def test_application_errors_with_http_200_are_not_accepted_as_zero_orders(payload):
    with pytest.raises(HoldboostResponseError) as caught:
        unwrap_response(payload)
    assert "private-key-must-not-print" not in str(caught.value)


@pytest.mark.parametrize(
    "page",
    [
        {"items": []},
        {"items": [], "total": -1},
        {"items": [], "total": True},
        {"items": [], "total": "bad"},
        {"items": [{"id": "x"}], "total": 0},
        {"items": [{}], "total": 1},
        {"orders": [], "pagination": {"total": 0}},
    ],
)
def test_incomplete_or_unknown_pages_do_not_produce_success(page):
    with pytest.raises(HoldboostResponseError):
        order_page(page)


def test_failed_order_details_are_not_misclassified_as_api_errors():
    order = {"id": "order", "status": "FAILED", "error": "delivery failed"}
    assert unwrap_response({"success": True, "data": order}) == order


async def test_html_response_has_clear_diagnostic(settings):
    client = HoldboostClient(
        settings,
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html>challenge</html>")),
            base_url="https://test.local",
        ),
    )
    try:
        with pytest.raises(HoldboostResponseError, match="не JSON"):
            await client.check_connection()
    finally:
        await client.close()


async def test_partial_orders_keep_api_price_without_counting_as_complete(settings):
    items = [
        {"id": "partial", "status": "PARTIAL", "total_price": "52.35", "created_at": "2026-12-18T10:00:00Z"},
        {"id": "completed", "status": "COMPLETED", "total_price": "20.15", "created_at": "2026-12-18T12:00:00Z"},
        {"id": "other-day", "status": "FUTURE_STATUS", "created_at": "2026-12-19T10:00:00Z"},
    ]
    client = HoldboostClient(
        settings,
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"items": items, "total": 3})),
            base_url="https://test.local",
        ),
    )
    try:
        async with client.batch():
            result = await client.collect(date(2026, 12, 18), ZoneInfo("Etc/GMT-2"))
            assert result.expense == Decimal("72.50")
            assert result.completed_count == 1
            with pytest.raises(ValueError, match="неизвестный статус"):
                await client.collect(date(2026, 12, 19), ZoneInfo("Etc/GMT-2"))
    finally:
        await client.close()
