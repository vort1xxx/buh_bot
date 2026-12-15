import argparse
import asyncio
import logging
import os
import re
from pathlib import Path

from aiogram import Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from salesbot.config import Settings
from salesbot.database import Database
from salesbot.integrations.holdboost import HoldboostClient
from salesbot.integrations.playerok import PlayerokClient
from salesbot.logging_setup import configure_logging
from salesbot.service import AnalyticsService
from salesbot.telegram import build_router
from salesbot.telegram_transport import create_bot


def process_lock(db_path):
    """Prevent two polling processes and duplicate scheduler sends on one VPS."""
    path = Path(str(db_path) + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            if path.stat().st_size == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise RuntimeError("Другой экземпляр бота уже использует эту базу") from None
    return handle


async def main():
    parser = argparse.ArgumentParser(description="Playerok analytics bot")
    parser.add_argument(
        "--check", action="store_true", help="Validate config and initialize SQLite without API calls"
    )
    args = parser.parse_args()
    os.umask(0o077)
    settings = Settings()
    redact = configure_logging(settings)
    lock = process_lock(settings.database_path)
    db = Database(settings.database_path)
    if args.check:
        logging.info("Configuration and SQLite checked successfully; no external API calls performed")
        db.close()
        lock.close()
        return
    bot = create_bot(settings, default=DefaultBotProperties(parse_mode="HTML"))
    holdboost = HoldboostClient(settings)
    scheduler = AsyncIOScheduler(timezone=settings.timezone)
    dispatcher = Dispatcher(storage=MemoryStorage())

    async def send(text, admin=False):
        match = re.search(r"/fix (\d{4}-\d{2}-\d{2})", text)
        markup = None
        if admin and match:
            markup = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="Ввести данные вручную", callback_data=f"fix:{match.group(1)}"
                        )
                    ]
                ]
            )
        await bot.send_message(settings.admin_id if admin else settings.chat_id, text, reply_markup=markup)

    service = AnalyticsService(settings, db, PlayerokClient(settings), holdboost, send, redact)

    def reschedule():
        hour, minute = map(int, db.setting("report_time", settings.report_time).split(":"))
        scheduler.add_job(
            service.scheduled,
            CronTrigger(hour=hour, minute=minute, timezone=service.zone),
            id="daily_report",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=86400,
        )

    dispatcher.include_router(build_router(service, db, settings, reschedule))
    reschedule()
    scheduler.add_job(service.scheduled, "interval", minutes=5, id="catchup", coalesce=True, max_instances=1)
    startup_task = None
    try:
        await bot.set_my_commands(
            [
                BotCommand(command=cmd, description=label)
                for cmd, label in (
                    ("start", "Меню и помощь"),
                    ("report", "Собрать вчера"),
                    ("refresh", "Обновить вчера"),
                    ("today", "Сегодня"),
                    ("yesterday", "Вчера"),
                    ("week", "7 дней"),
                    ("month", "30 дней"),
                    ("stats", "Статистика"),
                    ("audit", "Сверить продажи и выплаты"),
                    ("balance", "Баланс Playerok"),
                    ("add_expense", "Добавить расход"),
                    ("fix", "Исправить суммы"),
                    ("settings", "Настройки"),
                    ("export", "Экспорт CSV"),
                    ("errors", "Последние ошибки"),
                    ("cancel", "Отменить ввод"),
                )
            ]
        )
        scheduler.start()
        startup_task = asyncio.create_task(service.startup())
        await dispatcher.start_polling(bot, close_bot_session=False, tasks_concurrency_limit=4)
    finally:
        if scheduler.running:
            scheduler.shutdown(wait=False)
            await asyncio.sleep(0)
        if startup_task:
            startup_task.cancel()
            await asyncio.gather(startup_task, return_exceptions=True)
        await holdboost.close()
        await bot.session.close()
        db.close()
        lock.close()


def run():
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    run()
