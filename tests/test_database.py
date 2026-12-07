from datetime import date
from decimal import Decimal

import pytest

from salesbot.domain import HoldboostDay, PlayerokDay, Product
from salesbot.reports import daily_report, period_report

DAY = date(2026, 12, 5)


def test_upsert_zero_days_and_atomic_replacement_of_product_totals(db):
    db.save_sources(DAY, PlayerokDay(), HoldboostDay())
    db.save_sources(
        DAY, PlayerokDay(Decimal("94"), 1, products=[Product("p", "Name", 1, Decimal("94"))]), HoldboostDay()
    )
    db.save_sources(DAY, PlayerokDay(), HoldboostDay())
    assert len(db.rows(DAY, DAY)) == 1
    assert db.get(DAY)["net_profit"] == 0
    assert db.products(DAY, DAY) == []


def test_manual_overrides_survive_refresh_and_expense_deletion(db):
    db.save_sources(DAY, PlayerokDay(Decimal("94"), 1), HoldboostDay(Decimal("10"), 1))
    expense = db.add_expense(DAY, "реклама", "20.01", "тест")
    db.override(DAY, {"revenue": "-5", "extra_adjustment": "3.99"})
    db.save_sources(DAY, PlayerokDay(Decimal("999"), 5), HoldboostDay(Decimal("10"), 1))
    row = db.get(DAY)
    assert row["revenue"] == -500
    assert row["extra_expense"] == 2400
    assert row["net_profit"] == -3900
    assert "-5.00" in daily_report(db, DAY)
    db.delete_expense(expense)
    assert db.get(DAY)["net_profit"] == -1899
    db.clear_overrides(DAY)
    assert db.get(DAY)["revenue"] == 99900


def test_failed_source_is_unknown_not_zero_and_good_source_preserved(db):
    db.save_sources(DAY, PlayerokDay(Decimal("94"), 1), errors={"HoldBoost": "offline"})
    assert db.get(DAY)["holdboost_expense"] is None
    assert db.get(DAY)["net_profit"] is None
    assert db.get(DAY)["sync_status"] == "partial"
    db.save_sources(DAY, holdboost=HoldboostDay(), errors={"Playerok": "offline"})
    assert db.get(DAY)["revenue"] == 9400
    assert db.get(DAY)["playerok_status"] == "error"
    assert db.get(DAY)["sync_status"] == "partial"


def test_manual_recovery_of_completely_unavailable_day(db):
    db.ensure(DAY)
    db.override(
        DAY,
        {
            "revenue": "200",
            "operation_count": "2",
            "playerok_expense": "10",
            "holdboost_expense": "20",
            "extra_adjustment": "5",
        },
    )
    assert db.get(DAY)["net_profit"] == 16500
    assert db.get(DAY)["sync_status"] == "manual"


def test_period_top_uses_products_outside_daily_top_five(db):
    for day in (DAY, date(2026, 12, 6)):
        products = [Product(f"{day}-{i}", str(i), 1, Decimal("100")) for i in range(5)]
        products.append(Product("consistent", "Consistent", 1, Decimal("99")))
        db.save_sources(day, PlayerokDay(Decimal("599"), 6, products=products), HoldboostDay())
    assert db.products(DAY, date(2026, 12, 6))[0]["product_key"] == "consistent"
    assert db.products(DAY, date(2026, 12, 6))[0]["revenue"] == 19800


def test_csv_has_effective_money_and_unknowns_remain_blank(db):
    db.ensure(DAY)
    db.override(DAY, {"revenue": "-12.34"})
    result = db.export().decode("utf-8-sig")
    assert "-12.34" in result
    assert "partial" in result
    assert "нет данных" in period_report(db, DAY, DAY)


@pytest.mark.parametrize(
    "values",
    [{"operation_count": "1.5"}, {"operation_count": "-1"}, {"playerok_expense": "-3"}, {"unknown": "0"}],
)
def test_invalid_overrides_rejected_atomically(db, values):
    with pytest.raises(ValueError):
        db.override(DAY, values)
    assert db.get(DAY) is None
