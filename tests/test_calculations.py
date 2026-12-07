from datetime import date, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from salesbot.domain import aggregate_playerok, day_bounds, money
from tests.conftest import transaction

DAY = date(2026, 12, 5)
ZONE = ZoneInfo("Etc/GMT-2")


def aggregate(items, day=DAY):
    return aggregate_playerok(items, day, ZONE, lambda deal: ("p1", "Товар"))


def test_commission_rounded_per_sale_and_negative_preserved():
    result = aggregate(
        [
            transaction("1", "1", value="0.09"),
            transaction("2", "2", value="0.09"),
            transaction("3", "3", value="-100"),
        ]
    )
    assert result.revenue == Decimal("-93.84")
    assert result.operation_count == 3


def test_only_allowed_sale_statuses_and_promotion_not_withdrawals():
    items = [
        transaction(str(i), str(i), status=status)
        for i, status in enumerate(["PENDING", "PROCESSING", "CONFIRMED", "ROLLED_BACK", "FAILED"])
    ]
    items += [
        transaction("w", operation="WITHDRAW", value="5000"),
        transaction("b", operation="BUY", value="5000"),
        transaction("p", operation="ITEM_PREMIUM_PRIORITY", value="-50"),
        transaction("pf", operation="ITEM_PREMIUM_PRIORITY", status="FAILED", value="50"),
    ]
    result = aggregate(items)
    assert result.revenue == Decimal("282.00")
    assert result.operation_count == 3
    assert result.expense == Decimal("50.00")


def test_same_transaction_status_snapshots_in_either_order():
    pending = transaction(status="PENDING", value="100")
    frozen = transaction(status="PROCESSING", value="90")
    for items in ([pending, frozen], [frozen, pending]):
        result = aggregate(items)
        assert result.operation_count == 1
        assert result.revenue == Decimal("84.60")


def test_same_deal_new_transaction_next_day_remains_on_original_day():
    items = [
        transaction("a", status="PENDING"),
        transaction("b", status="PROCESSING", created="2026-12-06T01:00:00Z"),
    ]
    assert aggregate(items).operation_count == 1
    assert aggregate(items, DAY + timedelta(days=1)).operation_count == 0


def test_later_rollback_removes_deal_from_original_day():
    items = [transaction("a"), transaction("b", status="ROLLED_BACK", created="2026-12-06T01:00:00Z")]
    assert aggregate(items).operation_count == 0


def test_calendar_day_boundaries_in_utc_plus_two():
    items = [
        transaction("a", "a", created="2026-12-04T22:00:00Z"),
        transaction("b", "b", created="2026-12-05T21:59:59.999999Z"),
        transaction("c", "c", created="2026-12-05T22:00:00Z"),
        transaction("d", "d", created="2026-12-04T21:59:59.999999Z"),
    ]
    assert aggregate(items).operation_count == 2
    start, end = day_bounds(DAY, ZONE)
    assert (end - start).total_seconds() == 86400
    assert start.utcoffset().total_seconds() == 7200


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "bad", "1000000000001"])
def test_invalid_money_rejected(value):
    with pytest.raises(ValueError):
        money(value)
