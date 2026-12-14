import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from salesbot.reports import daily_report, period_report

logger = logging.getLogger(__name__)


class AnalyticsService:
    def __init__(self, settings, db, playerok, holdboost, send, redact=str):
        self.settings, self.db = settings, db
        self.playerok, self.holdboost = playerok, holdboost
        self.send, self.redact = send, redact
        self.lock = asyncio.Lock()
        self.scheduled_lock = asyncio.Lock()

    @asynccontextmanager
    async def batch(self):
        # Only real clients opt in; snapshots are isolated from other Telegram tasks by ContextVar.
        async with AsyncExitStack() as stack:
            for source in (self.playerok, self.holdboost):
                if callable(getattr(type(source), "batch", None)):
                    await stack.enter_async_context(source.batch())
            yield

    async def refresh_products(self, start, end):
        async with self.lock, self.batch():
            for row in self.db.rows(start, end):
                day = date.fromisoformat(row["day"])
                result, error = await self.retry(
                    "Playerok/top", day, lambda: self.playerok.collect_products(day, self.zone)
                )
                if error:
                    return False
                self.db.replace_products(day, result.products or [])
        return True

    @property
    def zone(self):
        return ZoneInfo(self.db.setting("timezone", self.settings.timezone))

    def today(self):
        return datetime.now(self.zone).date()

    async def refresh_sales(self, requested=()):
        """Reprice saved days once on upgrade, then check the selected dates for refunds."""
        async with self.lock:
            saved = self.db.saved_sales_counts()
            upgrade = not self.db.setting("playerok_sale_amounts")
            days = set(requested)
            if upgrade:
                days.update(saved)
            results = {}
            if days:

                async def read():
                    snapshots = await self.playerok.collect_days(days, self.zone)
                    for day in days:
                        stats = snapshots[day]
                        if saved.get(day) and not (stats.operation_count or stats.refund_count):
                            raise ValueError(f"В истории Playerok исчезли все сделки за {day}")
                    return snapshots

                results, error = await self.retry("Playerok/sales", min(days), read)
                if error:
                    return None
                self.db.update_sales({day: results[day] for day in days if day in saved})
            if upgrade:
                self.db.set_setting("playerok_sale_amounts", True)
            return results

    async def refresh_period(self, start, end):
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        async with self.batch():
            snapshots = await self.refresh_sales(days)
            if snapshots is None:
                return False
            today = self.today()
            for day in days:
                stats = snapshots[day]
                row = self.db.get(day)
                missing = not row or row["playerok_status"] != "ok" or row["holdboost_status"] != "ok"
                # Yesterday may still be an intraday snapshot until the scheduled run.
                recent = day in {today, today - timedelta(days=1)}
                if recent or ((stats.operation_count or stats.expense) and missing):
                    refreshed = await self.collect(day, force=True)
                    if refreshed["last_error"]:
                        return False
            return True

    async def retry(self, source, day, action):
        last = None
        for attempt in range(1, self.settings.retry_attempts + 1):
            try:
                return await action(), None
            except Exception as exc:
                last = self.redact(f"{type(exc).__name__}: {exc}")
                logger.exception("source=%s day=%s attempt=%s", source, day, attempt)
                self.db.error(source, f"Попытка {attempt}: {last}", day)
                if attempt < self.settings.retry_attempts:
                    await asyncio.sleep(self.settings.retry_delay * min(2 ** (attempt - 1), 8))
        return None, last

    async def collect(self, day, force=False, automatic=False):
        async with self.lock:
            current = self.db.get(day)
            mode = self.db.setting("duplicate_mode", self.settings.duplicate_mode)
            if current and mode == "skip" and not force and current["sync_status"] in {"ok", "manual"}:
                return current
            (playerok, p_error), (holdboost, h_error) = await asyncio.gather(
                self.retry("Playerok", day, lambda: self.playerok.collect(day, self.zone)),
                self.retry("HoldBoost", day, lambda: self.holdboost.collect(day, self.zone)),
            )
            errors = {
                source: error for source, error in (("Playerok", p_error), ("HoldBoost", h_error)) if error
            }
            row = self.db.save_sources(day, playerok, holdboost, errors)
            if errors:
                from html import escape

                details = "\n".join(f"{source}: {escape(error[:600])}" for source, error in errors.items())
                await self.notify(
                    f"⚠️ Не удалось обновить {day} после {self.settings.retry_attempts} попыток.\n{details}\n\n"
                    f"Введите данные вручную: /fix {day}\n"
                    "Форма запросит расходы Playerok, сумму продаж без возвратов, число операций, "
                    "расходы HoldBoost и прочие расходы. Известные суммы можно оставить.",
                    admin=True,
                )
            if automatic:
                await self.deliver(day)
            return row

    async def notify(self, text, admin=False):
        try:
            await self.send(text, admin=admin)
            return True
        except Exception as exc:
            logger.exception("Telegram notification failed")
            self.db.error("Telegram", self.redact(f"{type(exc).__name__}: {exc}"))
            return False

    async def deliver(self, day):
        row = self.db.get(day)
        # Failure alerts are independent of the no-sales rule.
        if row and not row["notified_at"] and row["sync_status"] in {"ok", "manual"}:
            if row["revenue"] != 0 or row["operation_count"] != 0:
                if await self.notify(daily_report(self.db, day)):
                    self.db.mark_notified(day)

    async def startup(self, now=None):
        """Bootstrap the previous seven complete calendar days once, including before noon."""
        now = (now or datetime.now(self.zone)).astimezone(self.zone)
        if await self.refresh_sales() is None:
            await self.notify(
                "⚠️ Не удалось пересчитать прежние продажи Playerok. Старые суммы сохранены. "
                "Повторите через /all. Подробности в /errors.",
                admin=True,
            )
        if self.db.setting("startup_history") is None:
            start = now.date() - timedelta(days=7)
            end = now.date() - timedelta(days=1)
            if self.settings.initial_date:
                start = max(start, self.settings.initial_date)
            if start <= end:
                self.db.set_setting(
                    "startup_history", {"start": str(start), "end": str(end), "reported": False}
                )
                first = self.db.setting("initial_date")
                desired = self.settings.initial_date or start
                if first is None or desired < date.fromisoformat(first):
                    self.db.set_setting("initial_date", str(desired))
        await self.scheduled(now)

    async def deliver_startup_history(self, history):
        start, end = date.fromisoformat(history["start"]), date.fromisoformat(history["end"])
        rows = self.db.rows(start, end)
        if len(rows) != (end - start).days + 1 or any(
            row["sync_status"] not in {"ok", "manual"} for row in rows
        ):
            return
        if any(row["revenue"] != 0 or row["operation_count"] != 0 for row in rows):
            report = "<b>📚 История перед первым запуском</b>\n" + period_report(self.db, start, end)
            if not await self.notify(report):
                return
        # The summary replaces seven separate daily messages. Persist completion across restarts.
        for row in rows:
            self.db.mark_notified(row["day"])
        self.db.set_setting("startup_history", {**history, "reported": True})

    async def scheduled(self, now=None):
        if self.scheduled_lock.locked():
            return
        async with self.scheduled_lock, self.batch():
            try:
                now = now or datetime.now(self.zone)
                now = now.astimezone(self.zone)
                clock = self.db.setting("report_time", self.settings.report_time)
                last_due = now.date() - timedelta(days=1 if now.strftime("%H:%M") >= clock else 2)
                history = self.db.setting("startup_history")
                pending_history = history and not history["reported"]
                if pending_history:
                    last_due = max(last_due, date.fromisoformat(history["end"]))
                first = self.db.setting("initial_date")
                if first is None:
                    first = str(self.settings.initial_date or (now.date() - timedelta(days=7)))
                    self.db.set_setting("initial_date", first)
                day = date.fromisoformat(first)
                collected = 0
                # Completed rows are scanned cheaply; only missing dates incur API work.
                while day <= last_due:
                    row = self.db.get(day)
                    in_history = pending_history and history["start"] <= str(day) <= history["end"]
                    if (
                        row is None
                        or row["sync_status"] == "partial"
                        or row["last_error"]
                        or not self.db.setting(f"finalized:{day}")
                    ):
                        # Don't repeat five failed API attempts every five minutes.
                        attempt_key = f"auto_attempt:{day}"
                        if self.db.setting(attempt_key) != str(now.date()):
                            if collected >= self.settings.catchup_batch:
                                break
                            # Finalize an earlier intraday snapshot, even in skip mode.
                            await self.collect(day, automatic=not in_history, force=True)
                            self.db.set_setting(attempt_key, str(now.date()))
                            self.db.set_setting(f"finalized:{day}", True)
                            collected += 1
                    elif not in_history:
                        await self.deliver(day)
                    day += timedelta(days=1)
                if pending_history:
                    await self.deliver_startup_history(history)
            except Exception as exc:
                logger.exception("Scheduled collection failed")
                message = self.redact(f"{type(exc).__name__}: {exc}")
                self.db.error("Scheduler", message)
                from html import escape

                await self.notify(f"⚠️ Ошибка планировщика: {escape(message[:800])}", admin=True)
