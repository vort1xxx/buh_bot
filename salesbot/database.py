import csv
import io
import json
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

from salesbot.domain import OVERRIDE_FIELDS, ZERO, cents, rub

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS daily_stats (
    day TEXT PRIMARY KEY,
    revenue INTEGER,
    operation_count INTEGER CHECK(operation_count >= 0),
    playerok_expense INTEGER,
    holdboost_expense INTEGER,
    holdboost_completed INTEGER,
    extra_expense INTEGER NOT NULL DEFAULT 0,
    net_profit INTEGER,
    playerok_status TEXT NOT NULL DEFAULT 'pending',
    holdboost_status TEXT NOT NULL DEFAULT 'pending',
    sync_status TEXT NOT NULL DEFAULT 'pending',
    last_error TEXT,
    updated_at TEXT NOT NULL,
    notified_at TEXT
);
CREATE TABLE IF NOT EXISTS daily_products (
    day TEXT NOT NULL REFERENCES daily_stats(day) ON DELETE CASCADE,
    product_key TEXT NOT NULL,
    name TEXT NOT NULL,
    operation_count INTEGER NOT NULL,
    revenue INTEGER NOT NULL,
    PRIMARY KEY(day, product_key)
);
CREATE TABLE IF NOT EXISTS manual_expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    category TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK(amount > 0),
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS expenses_day ON manual_expenses(day);
CREATE TABLE IF NOT EXISTS daily_overrides (
    day TEXT NOT NULL REFERENCES daily_stats(day) ON DELETE CASCADE,
    field TEXT NOT NULL,
    value INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(day, field)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS error_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT,
    source TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);
PRAGMA user_version=1;
"""


def utcnow():
    return datetime.now(UTC).isoformat()


class Database:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version > 1:
            raise RuntimeError("База создана более новой версией бота")
        self.conn.executescript(SCHEMA)

    def close(self):
        self.conn.close()

    def setting(self, key, default=None):
        row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self, key, value):
        with self.conn:
            self.conn.execute(
                "INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )

    def _ensure(self, day):
        self.conn.execute(
            "INSERT OR IGNORE INTO daily_stats(day,updated_at) VALUES (?,?)", (str(day), utcnow())
        )

    def ensure(self, day):
        with self.conn:
            self._ensure(day)
            self._recalculate(day)

    def _recalculate(self, day):
        row = dict(self.conn.execute("SELECT * FROM daily_stats WHERE day=?", (str(day),)).fetchone())
        overrides = dict(
            self.conn.execute("SELECT field,value FROM daily_overrides WHERE day=?", (str(day),))
        )
        effective = {
            key: overrides.get(key, row[key])
            for key in ("revenue", "operation_count", "playerok_expense", "holdboost_expense")
        }
        expense_rows = self.conn.execute(
            "SELECT amount FROM manual_expenses WHERE day=? AND deleted_at IS NULL", (str(day),)
        )
        extra = cents(
            sum((rub(item[0]) for item in expense_rows), ZERO) + rub(overrides.get("extra_adjustment", 0))
        )
        complete = all(value is not None for value in effective.values())
        profit = (
            cents(
                rub(effective["revenue"])
                - rub(effective["playerok_expense"])
                - rub(effective["holdboost_expense"])
                - rub(extra)
            )
            if complete
            else None
        )
        # Earlier values survive a failed refresh, but are not a fresh successful report.
        playerok_confirmed = row["playerok_status"] != "error" or all(
            key in overrides for key in ("revenue", "operation_count", "playerok_expense")
        )
        holdboost_confirmed = row["holdboost_status"] != "error" or "holdboost_expense" in overrides
        status = (
            ("manual" if overrides else "ok")
            if complete and playerok_confirmed and holdboost_confirmed
            else "partial"
        )
        self.conn.execute(
            "UPDATE daily_stats SET extra_expense=?,net_profit=?,sync_status=?,updated_at=? WHERE day=?",
            (extra, profit, status, utcnow(), str(day)),
        )

    def save_sources(self, day, playerok=None, holdboost=None, errors=None):
        errors = errors or {}
        with self.conn:
            self._ensure(day)
            if playerok is not None:
                self.conn.execute(
                    """UPDATE daily_stats SET revenue=?,operation_count=?,playerok_expense=?,
                    playerok_status='ok' WHERE day=?""",
                    (cents(playerok.revenue), playerok.operation_count, cents(playerok.expense), str(day)),
                )
                if playerok.products is not None:
                    self._replace_products(day, playerok.products)
            elif "Playerok" in errors:
                self.conn.execute("UPDATE daily_stats SET playerok_status='error' WHERE day=?", (str(day),))
            if holdboost is not None:
                self.conn.execute(
                    "UPDATE daily_stats SET holdboost_expense=?,holdboost_completed=?,"
                    "holdboost_status='ok' WHERE day=?",
                    (cents(holdboost.expense), holdboost.completed_count, str(day)),
                )
            elif "HoldBoost" in errors:
                self.conn.execute("UPDATE daily_stats SET holdboost_status='error' WHERE day=?", (str(day),))
            self.conn.execute(
                "UPDATE daily_stats SET last_error=? WHERE day=?",
                (json.dumps(errors, ensure_ascii=False) if errors else None, str(day)),
            )
            self._recalculate(day)
        return self.get(day)

    def _replace_products(self, day, products):
        self.conn.execute("DELETE FROM daily_products WHERE day=?", (str(day),))
        self.conn.executemany(
            "INSERT INTO daily_products VALUES (?,?,?,?,?)",
            [(str(day), p.key, p.name, p.count, cents(p.revenue)) for p in products],
        )

    def replace_products(self, day, products):
        with self.conn:
            self._replace_products(day, products)

    def get(self, day):
        row = self.conn.execute("SELECT * FROM daily_stats WHERE day=?", (str(day),)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["overrides"] = dict(
            self.conn.execute("SELECT field,value FROM daily_overrides WHERE day=?", (str(day),))
        )
        for key, value in result["overrides"].items():
            if key != "extra_adjustment":
                result[key] = value
        result["missing"] = [
            key
            for key in ("revenue", "operation_count", "playerok_expense", "holdboost_expense")
            if result[key] is None
        ]
        return result

    def rows(self, start: date, end: date):
        days = self.conn.execute(
            "SELECT day FROM daily_stats WHERE day BETWEEN ? AND ? ORDER BY day", (str(start), str(end))
        ).fetchall()
        return [self.get(row[0]) for row in days]

    def first_day(self):
        value = self.conn.execute("SELECT MIN(day) FROM daily_stats").fetchone()[0]
        return date.fromisoformat(value) if value else None

    def saved_sales_counts(self):
        return {
            date.fromisoformat(row[0]): row[1]
            for row in self.conn.execute(
                "SELECT day,operation_count FROM daily_stats WHERE revenue IS NOT NULL"
            )
        }

    def update_sales(self, days):
        """Replace only API sales. Preserve expenses, overrides and delivery state."""
        with self.conn:
            for day, sales in days.items():
                revenue, count = cents(sales.revenue), sales.operation_count
                updated = self.conn.execute(
                    """UPDATE daily_stats SET revenue=?, operation_count=?
                    WHERE day=? AND revenue IS NOT NULL AND (revenue != ? OR operation_count != ?)""",
                    (revenue, count, str(day), revenue, count),
                )
                if updated.rowcount:
                    self._recalculate(day)

    def override(self, day, values):
        if not values or not values.keys() <= OVERRIDE_FIELDS:
            raise ValueError("Неизвестное поле корректировки")
        encoded = {}
        for key, value in values.items():
            if key == "operation_count":
                number = int(value)
                if str(number) != str(value) or number < 0 or number > 1_000_000_000:
                    raise ValueError("Количество должно быть целым неотрицательным числом")
                encoded[key] = number
            else:
                encoded[key] = cents(value)
                if key in {"playerok_expense", "holdboost_expense"} and encoded[key] < 0:
                    raise ValueError("Расходы не могут быть отрицательными")
        with self.conn:
            self._ensure(day)
            self.conn.executemany(
                "INSERT INTO daily_overrides VALUES (?,?,?,?) ON CONFLICT(day,field) "
                "DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                [(str(day), key, value, utcnow()) for key, value in encoded.items()],
            )
            self._recalculate(day)

    def clear_overrides(self, day):
        with self.conn:
            self._ensure(day)
            self.conn.execute("DELETE FROM daily_overrides WHERE day=?", (str(day),))
            self._recalculate(day)

    def add_expense(self, day, category, amount, note=""):
        value = cents(amount)
        if value <= 0 or not 1 <= len(category) <= 60 or len(note) > 500:
            raise ValueError("Нужна положительная сумма, категория до 60 и заметка до 500 символов")
        with self.conn:
            self._ensure(day)
            cursor = self.conn.execute(
                "INSERT INTO manual_expenses(day,category,amount,note,created_at) VALUES (?,?,?,?,?)",
                (str(day), category, value, note, utcnow()),
            )
            self._recalculate(day)
            return cursor.lastrowid

    def delete_expense(self, expense_id):
        row = self.conn.execute(
            "SELECT day FROM manual_expenses WHERE id=? AND deleted_at IS NULL", (expense_id,)
        ).fetchone()
        if not row:
            raise ValueError("Расход не найден или уже удалён")
        with self.conn:
            self.conn.execute("UPDATE manual_expenses SET deleted_at=? WHERE id=?", (utcnow(), expense_id))
            self._recalculate(row[0])

    def expenses(self, day):
        return [
            dict(row)
            for row in self.conn.execute(
                "SELECT * FROM manual_expenses WHERE day=? AND deleted_at IS NULL ORDER BY id DESC LIMIT 30",
                (str(day),),
            )
        ]

    def products(self, start, end):
        # Aggregate ALL daily products in Decimal before selecting a period's top five.
        totals = {}
        for row in self.conn.execute(
            "SELECT * FROM daily_products WHERE day BETWEEN ? AND ? ORDER BY day", (str(start), str(end))
        ):
            item = totals.setdefault(
                row["product_key"],
                {
                    "product_key": row["product_key"],
                    "name": row["name"],
                    "operation_count": 0,
                    "revenue": ZERO,
                },
            )
            item["name"] = row["name"]
            item["operation_count"] += row["operation_count"]
            item["revenue"] += rub(row["revenue"])
        ranked = sorted(
            totals.values(),
            key=lambda item: (-item["revenue"], -item["operation_count"], item["product_key"]),
        )
        return [{**item, "revenue": cents(item["revenue"])} for item in ranked[:5]]

    def mark_notified(self, day):
        with self.conn:
            self.conn.execute("UPDATE daily_stats SET notified_at=? WHERE day=?", (utcnow(), str(day)))

    def error(self, source, message, day=None):
        with self.conn:
            self.conn.execute(
                "INSERT INTO error_log(day,source,message,created_at) VALUES (?,?,?,?)",
                (str(day) if day else None, source, message[:12000], utcnow()),
            )

    def errors(self):
        return [dict(row) for row in self.conn.execute("SELECT * FROM error_log ORDER BY id DESC LIMIT 10")]

    def export(self):
        output = io.StringIO(newline="")
        writer = csv.writer(output, delimiter=";")
        writer.writerow(
            [
                "day",
                "revenue",
                "operation_count",
                "playerok_expense",
                "holdboost_expense",
                "extra_expense",
                "net_profit",
                "holdboost_completed",
                "sync_status",
                "playerok_status",
                "holdboost_status",
                "updated_at",
                "last_error",
            ]
        )
        for row in self.rows(date.min, date.max):
            writer.writerow(
                [
                    row["day"],
                    *[str(rub(row[key])) if row[key] is not None else "" for key in ("revenue",)],
                    row["operation_count"],
                    *[
                        str(rub(row[key])) if row[key] is not None else ""
                        for key in ("playerok_expense", "holdboost_expense", "extra_expense", "net_profit")
                    ],
                    row["holdboost_completed"],
                    row["sync_status"],
                    row["playerok_status"],
                    row["holdboost_status"],
                    row["updated_at"],
                    row["last_error"],
                ]
            )
        return output.getvalue().encode("utf-8-sig")
