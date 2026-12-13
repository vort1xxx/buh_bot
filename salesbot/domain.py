from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

CENT = Decimal("0.01")
ZERO = Decimal("0.00")
ALLOWED_STATUSES = {"PENDING", "PROCESSING", "CONFIRMED"}
STATUS_RANKS = {"PENDING": 0, "PROCESSING": 1, "CONFIRMED": 2, "FAILED": 3, "ROLLED_BACK": 4}
MONEY_FIELDS = {"revenue", "playerok_expense", "holdboost_expense", "extra_adjustment"}
OVERRIDE_FIELDS = MONEY_FIELDS | {"operation_count"}


def money(value) -> Decimal:
    try:
        result = Decimal(str(value).replace(",", "."))
        if not result.is_finite() or abs(result) > Decimal("1000000000000"):
            raise ValueError("Недопустимая сумма")
        return result.quantize(CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError("Некорректная сумма") from exc


def cents(value) -> int:
    return int(money(value) * 100)


def rub(value: int) -> Decimal:
    return (Decimal(value) / 100).quantize(CENT)


def day_bounds(day: date, zone: ZoneInfo):
    start = datetime.combine(day, time.min, zone)
    return start, datetime.combine(day + timedelta(days=1), time.min, zone)


def timestamp(value) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("API вернул дату без часового пояса")
    return parsed


def enum_name(value) -> str:
    return getattr(value, "name", str(value))


def transaction_version(tx):
    return timestamp(tx.completed_at or tx.created_at), STATUS_RANKS.get(enum_name(tx.status), 9), str(tx.id)


def unique_transactions(transactions):
    by_id = {}
    for tx in transactions:
        # A repeated page can include an older status snapshot.
        if tx.id not in by_id or transaction_version(tx) > transaction_version(by_id[tx.id]):
            by_id[tx.id] = tx
    return list(by_id.values())


def sale_groups(transactions):
    """Group deduplicated SELL records so a status change never creates another sale."""
    sales = {}
    for tx in transactions:
        if enum_name(tx.operation) != "SELL":
            continue
        deal_id = getattr(getattr(tx, "props", None), "deal_id", None)
        key = f"deal:{deal_id}" if deal_id else f"tx:{tx.id}"
        sales.setdefault(key, []).append(tx)
    return sales.values()


def confirmed_payouts(transactions, start, end, zone):
    """Total debited on withdrawals in deduplicated history, by settlement date."""
    total, count = ZERO, 0
    for tx in transactions:
        if enum_name(tx.operation) != "WITHDRAW" or enum_name(tx.status) != "CONFIRMED":
            continue
        day = timestamp(tx.completed_at or tx.created_at).astimezone(zone).date()
        if not start <= day <= end:
            continue
        count += 1
        if getattr(tx, "value", None) is None:
            total = None
        elif total is not None:
            total += abs(money(tx.value))
    return total, count


@dataclass
class Product:
    key: str
    name: str
    count: int = 0
    revenue: Decimal = ZERO


@dataclass
class PlayerokDay:
    revenue: Decimal = ZERO
    operation_count: int = 0
    expense: Decimal = ZERO
    products: list[Product] | None = field(default_factory=list)
    # Distinguish an explicit refund from an unexpectedly missing API history.
    refund_count: int = 0


@dataclass
class HoldboostDay:
    expense: Decimal = ZERO
    completed_count: int = 0


def aggregate_playerok_days(
    transactions, days, zone: ZoneInfo, product_lookup=None
) -> dict[date, PlayerokDay]:
    """Assign one final seller amount per deal to the day of its first SELL."""
    results = {day: PlayerokDay(products=None) for day in days}
    transactions = unique_transactions(transactions)
    for tx in transactions:
        if enum_name(tx.operation) not in {"ITEM_DEFAULT_PRIORITY", "ITEM_PREMIUM_PRIORITY"}:
            continue
        day = timestamp(tx.created_at).astimezone(zone).date()
        if day in results and enum_name(tx.status) == "CONFIRMED":
            results[day].expense += abs(money(tx.value))

    products = {}
    for group in sale_groups(transactions):
        day = min(timestamp(tx.created_at) for tx in group).astimezone(zone).date()
        if day not in results:
            continue
        current = max(group, key=transaction_version)
        status = enum_name(current.status)
        if status == "ROLLED_BACK":
            results[day].refund_count += 1
        if status not in ALLOWED_STATUSES:
            continue
        # The seller amount in Playerok is final. A payout never changes this sale.
        value = money(current.value)
        result = results[day]
        result.revenue += value
        result.operation_count += 1
        if product_lookup is not None:
            deal_id = getattr(getattr(current, "props", None), "deal_id", None)
            key, name = product_lookup(deal_id) if deal_id else ("unknown", "Товар не указан API")
            by_key = products.setdefault(day, {})
            product = by_key.setdefault(str(key), Product(str(key), str(name)[:180]))
            product.count += 1
            product.revenue += value

    if product_lookup is not None:
        for day, result in results.items():
            result.products = list(products.get(day, {}).values())
    return results


def aggregate_playerok(transactions, day: date, zone: ZoneInfo, product_lookup) -> PlayerokDay:
    return aggregate_playerok_days(transactions, [day], zone, product_lookup)[day]
