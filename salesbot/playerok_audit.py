"""Read-only reconciliation of fresh API history with saved daily aggregates."""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from salesbot.domain import (
    ZERO,
    PlayerokDay,
    aggregate_playerok,
    cents,
    enum_name,
    money,
    timestamp,
    unique_transactions,
)
from salesbot.reports import amount


@dataclass
class PlayerokAudit:
    days: dict[date, PlayerokDay]
    withdrawals: Decimal
    withdrawal_count: int
    first_sale: date | None
    last_sale: date | None


def audit_history(transactions, start, end, zone):
    transactions = unique_transactions(transactions)
    days = {}
    day = start
    while day <= end:
        days[day] = aggregate_playerok(transactions, day, zone, None)
        day += timedelta(days=1)
    sale_dates = [
        timestamp(tx.created_at).astimezone(zone).date()
        for tx in transactions
        if enum_name(tx.operation) == "SELL"
    ]
    withdrawals, count = ZERO, 0
    for tx in transactions:
        if enum_name(tx.operation) != "WITHDRAW" or enum_name(tx.status) != "CONFIRMED":
            continue
        day = timestamp(tx.completed_at or tx.created_at).astimezone(zone).date()
        if start <= day <= end:
            withdrawals += abs(money(tx.value))
            count += 1
    return PlayerokAudit(
        days, money(withdrawals), count, min(sale_dates, default=None), max(sale_dates, default=None)
    )


def audit_report(audit, db, start, end):
    api_revenue = cents(sum((day.revenue for day in audit.days.values()), ZERO))
    rows = {date.fromisoformat(row["day"]): row for row in db.rows(start, end)}
    saved = sum(row["revenue"] for row in rows.values() if row["revenue"] is not None)
    missing, different, manual = [], [], []
    for day, fresh in audit.days.items():
        row = rows.get(day)
        if row is None or row["revenue"] is None:
            missing.append(day)
            continue
        if "revenue" in row["overrides"]:
            manual.append(day)
        if row["revenue"] != cents(fresh.revenue) or row["operation_count"] != fresh.operation_count:
            different.append(day)
    text = (
        f"<b>🔎 Сверка Playerok {start:%d.%m.%Y} — {end:%d.%m.%Y}</b>\n"
        f"Продажи по свежей истории API (−6%): {amount(api_revenue)}\n"
        f"Учтено продаж: {sum(day.operation_count for day in audit.days.values())}\n"
        f"Выручка в сохранённых днях: {amount(saved)}\n"
        f"Разница API − сохранённое: {amount(api_revenue - saved)}\n\n"
        f"Подтверждённые выплаты: {audit.withdrawal_count}\n"
        f"Сумма операций выплат в API: {amount(cents(audit.withdrawals))}\n"
        "Выплаты отнесены к дате завершения (если её нет — создания). "
        "Сумма операции может отличаться от суммы к получению; повторно к продажам она не прибавляется.\n"
    )
    if audit.first_sale is not None:
        text += f"Даты продаж, доступных в API: {audit.first_sale:%d.%m.%Y} — {audit.last_sale:%d.%m.%Y}.\n"
    else:
        text += "API не вернул ни одной операции продажи за всю доступную историю.\n"
    if missing:
        text += f"Без сохранённой выручки: {len(missing)} дн.\n"
    if different:
        text += "Расхождения по дням: " + ", ".join(str(day) for day in different[:8]) + ".\n"
    if manual:
        text += (
            f"Ручная корректировка выручки: {len(manual)} дн.; она имеет приоритет над API "
            "и сохраняется при пересборе.\n"
        )
    if missing or different:
        text += f"Для пересбора: /set duplicate_mode update, затем /backfill {start} {end}."
    else:
        text += "Сохранённая выручка и количество продаж совпадают со свежей историей API."
    return text
