"""Read-only reconciliation of fresh API history with saved daily aggregates."""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from salesbot.domain import (
    ZERO,
    PlayerokBalance,
    PlayerokDay,
    aggregate_playerok,
    cents,
    confirmed_payouts,
    enum_name,
    timestamp,
    unique_transactions,
)
from salesbot.reports import amount


@dataclass
class PlayerokAudit:
    days: dict[date, PlayerokDay]
    withdrawals: Decimal | None
    withdrawal_count: int
    first_sale: date | None
    last_sale: date | None
    balance: PlayerokBalance | None = None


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
    withdrawals, count = confirmed_payouts(transactions, start, end, zone)
    return PlayerokAudit(
        days, withdrawals, count, min(sale_dates, default=None), max(sale_dates, default=None)
    )


def payout_report(audit):
    payout = amount(cents(audit.withdrawals) if audit.withdrawals is not None else None)
    lines = [f"Подтверждённые выплаты ({audit.withdrawal_count}) — {payout}"]
    if audit.balance is not None:
        if audit.balance.current is None:
            lines.append("Остаток на Playerok недоступен.")
        else:
            lines.append(f"Остаток на Playerok — {amount(cents(audit.balance.current))}")
            revenue = audit.balance.revenue
            if revenue is None:
                lines.append("Нет суммы выплат для расчёта выручки по остатку.")
            else:
                lines.append(f"<b>Выручка: {amount(cents(revenue))}</b> (остаток + списанные выплаты)")
    lines.append(
        "Выплаты учтены по дате завершения или, если её нет, создания. Взята вся сумма списания до комиссии."
    )
    return "\n".join(lines)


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
        f"{payout_report(audit)}\n\n"
        f"Продажи по свежей истории API (−6%): {amount(api_revenue)}\n"
        f"Учтено продаж: {sum(day.operation_count for day in audit.days.values())}\n"
        f"Продажи в сохранённых днях (−6%): {amount(saved)}\n"
        f"Разница API − сохранённое: {amount(api_revenue - saved)}\n\n"
    )
    if audit.first_sale is not None:
        text += f"Даты продаж, доступных в API: {audit.first_sale:%d.%m.%Y} — {audit.last_sale:%d.%m.%Y}.\n"
    else:
        text += "API не вернул ни одной операции продажи за всю доступную историю.\n"
    if missing:
        dates = ", ".join(str(day) for day in missing)
        missing_total = sum(cents(audit.days[day].revenue) for day in missing)
        text += f"Без сохранённой выручки: {len(missing)} дн. ({dates}).\n"
        text += f"Выручка за пропущенные дни по API — {amount(missing_total)}.\n"
    if different:
        text += "Расхождения по дням: " + ", ".join(str(day) for day in different[:8]) + ".\n"
    if manual:
        text += (
            f"Ручная корректировка выручки: {len(manual)} дн.; она имеет приоритет над API "
            "и сохраняется при пересборе.\n"
        )
    if len(missing) == 1 and not different:
        text += f"Загрузить этот день — /refresh {missing[0]}"
    elif missing or different:
        text += f"Для пересбора: /set duplicate_mode update, затем /backfill {start} {end}."
    else:
        text += "Сохранённая выручка и количество продаж совпадают со свежей историей API."
    return text
