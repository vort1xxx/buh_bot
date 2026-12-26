from datetime import date, timedelta
from decimal import Decimal

from salesbot.domain import ZERO, cents, rub


def amount(value, *, trim_whole=False):
    if value is None:
        return "нет данных"
    precision = 0 if trim_whole and value % 100 == 0 else 2
    return f"{rub(value):,.{precision}f} ₽".replace(",", " ")


def profit_after_sbp(value: int | None) -> int | None:
    """Estimate 4% SBP on positive profit only; stored sale and expense data are unchanged."""
    if value is None or value <= 0:
        return value
    return cents(rub(value) * Decimal("0.96"))


def daily_report(db, day):
    row = db.get(day)
    if row is None:
        return f"За {day:%d.%m.%Y} данные ещё не собирались. Используйте /report {day}."
    profit = profit_after_sbp(row["net_profit"])
    count = row["operation_count"] if row["operation_count"] is not None else "нет данных"
    labels = {"ok": "собран", "manual": "с ручными корректировками", "partial": "неполные данные"}
    text = (
        f"<b>📊 Отчёт за {day:%d.%m.%Y}</b>\n"
        f"Итоговая выручка: <b>{amount(row['revenue'])}</b>\n"
        f"Учтено операций: {count}\n\n"
        f"Продвижение Playerok: {amount(row['playerok_expense'])}\n"
        f"HoldBoost: {amount(row['holdboost_expense'])}\n"
        f"Выполнено заказов HoldBoost: {row['holdboost_completed'] if row['holdboost_completed'] is not None else 'нет данных'}\n"
        f"Прочие расходы: {amount(row['extra_expense'])}\n"
        f"<b>Чистая прибыль: {amount(profit)}</b>\n\n"
        f"Статус: {labels.get(row['sync_status'], row['sync_status'])}."
    )
    if row["playerok_status"] == "error" or row["holdboost_status"] == "error":
        text += "\n⚠️ Последнее обновление API не удалось; прежние успешные данные сохранены."
    if row["sync_status"] == "partial":
        text += f"\nЗаполнить недостающее: «✏️ Исправить день» → {day}"
    prev = db.get(day - timedelta(days=1))
    prev_profit = profit_after_sbp(prev["net_profit"]) if prev else None
    if profit is not None and prev_profit is not None:
        delta = profit - prev_profit
        text += f"\nИзменение прибыли ко вчера: {'+' if delta >= 0 else ''}{amount(delta)}"
    return text


def period_report(db, start: date, end: date):
    rows = db.rows(start, end)
    if not rows:
        return "За выбранный период ещё нет записей."
    totals = {}
    for key in (
        "revenue",
        "operation_count",
        "playerok_expense",
        "holdboost_expense",
        "extra_expense",
        "net_profit",
    ):
        if not all(row[key] is not None for row in rows):
            totals[key] = None
        elif key == "operation_count":
            totals[key] = sum(row[key] for row in rows)
        else:
            totals[key] = cents(sum((rub(row[key]) for row in rows), ZERO))
    return (
        f"<b>📈 {start:%d.%m.%Y} — {end:%d.%m.%Y}</b>\n"
        f"Выручка: {amount(totals['revenue'])}\n"
        f"Операций: {totals['operation_count'] if totals['operation_count'] is not None else 'нет данных'}\n"
        f"Playerok: {amount(totals['playerok_expense'])}\n"
        f"HoldBoost: {amount(totals['holdboost_expense'])}\n"
        f"Прочие расходы: {amount(totals['extra_expense'])}\n"
        f"<b>Прибыль: {amount(profit_after_sbp(totals['net_profit']))}</b>"
    )
