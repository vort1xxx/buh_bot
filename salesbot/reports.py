from datetime import date, timedelta
from html import escape

from salesbot.domain import ZERO, PlayerokBalance, cents, rub


def amount(value):
    return f"{rub(value):,.2f} ₽".replace(",", " ") if value is not None else "нет данных"


def top_text(products):
    if not products:
        return "Нет данных о товарах."
    return "\n".join(
        f"{i}. {escape(p['name'])} — {p['operation_count']} шт., {amount(p['revenue'])}"
        for i, p in enumerate(products, 1)
    )


def daily_report(db, day):
    row = db.get(day)
    if row is None:
        return f"За {day:%d.%m.%Y} данные ещё не собирались. Используйте /report {day}."
    count = row["operation_count"] if row["operation_count"] is not None else "нет данных"
    labels = {"ok": "собран", "manual": "с ручными корректировками", "partial": "неполные данные"}
    text = (
        f"<b>📊 Отчёт за {day:%d.%m.%Y}</b>\n"
        f"Итоговая выручка (−6%): <b>{amount(row['revenue'])}</b>\n"
        f"Учтено операций: {count}\n\n"
        f"Продвижение Playerok: {amount(row['playerok_expense'])}\n"
        f"HoldBoost: {amount(row['holdboost_expense'])}\n"
        f"Выполнено заказов HoldBoost: {row['holdboost_completed'] if row['holdboost_completed'] is not None else 'нет данных'}\n"
        f"Прочие расходы: {amount(row['extra_expense'])}\n"
        f"<b>Чистая прибыль: {amount(row['net_profit'])}</b>\n\n"
        f"Статус: {labels.get(row['sync_status'], row['sync_status'])}."
    )
    if row["playerok_status"] == "error" or row["holdboost_status"] == "error":
        text += "\n⚠️ Последнее обновление API не удалось; прежние успешные данные сохранены."
    if row["sync_status"] == "partial":
        text += f"\nЗаполнить недостающее: /fix {day}"
    prev = db.get(day - timedelta(days=1))
    if row["net_profit"] is not None and prev and prev["net_profit"] is not None:
        delta = cents(rub(row["net_profit"]) - rub(prev["net_profit"]))
        text += f"\nИзменение прибыли ко вчера: {'+' if delta >= 0 else ''}{amount(delta)}"
    return text


def period_report(db, start: date, end: date, *, balance: PlayerokBalance | None = None):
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
    # Use the current balance once per summary, never once per saved day.
    label = "Выручка (−6%)"
    warning = ""
    if balance is not None:
        label = "Выручка"
        revenue = balance.revenue
        totals["revenue"] = cents(revenue) if revenue is not None else None
        expenses = [totals[key] for key in ("playerok_expense", "holdboost_expense", "extra_expense")]
        totals["net_profit"] = (
            totals["revenue"] - sum(expenses) if revenue is not None and None not in expenses else None
        )
        if revenue is None:
            warning = "⚠️ Не удалось получить остаток или сумму выплат Playerok. Повторите запрос.\n"
    return (
        f"<b>📈 {start:%d.%m.%Y} — {end:%d.%m.%Y}</b>\n"
        f"{warning}"
        f"{label}: {amount(totals['revenue'])}\n"
        f"Операций: {totals['operation_count'] if totals['operation_count'] is not None else 'нет данных'}\n"
        f"Playerok: {amount(totals['playerok_expense'])}\n"
        f"HoldBoost: {amount(totals['holdboost_expense'])}\n"
        f"Прочие расходы: {amount(totals['extra_expense'])}\n"
        f"<b>Прибыль: {amount(totals['net_profit'])}</b>"
    )
