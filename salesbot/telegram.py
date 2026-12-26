import logging
import shlex
from datetime import date, timedelta
from html import escape

from aiogram import BaseMiddleware, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from salesbot.config import Settings
from salesbot.domain import money, rub
from salesbot.playerok_audit import audit_report
from salesbot.reports import amount, daily_report, period_report

logger = logging.getLogger(__name__)
MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📊 Собрать отчёт"), KeyboardButton(text="🔄 Обновить")],
        [KeyboardButton(text="📈 Статистика"), KeyboardButton(text="💰 Баланс")],
        [KeyboardButton(text="➕ Расход"), KeyboardButton(text="✏️ Исправить день")],
        [KeyboardButton(text="⚙️ Настройки"), KeyboardButton(text="⚠️ Ошибки")],
    ],
    resize_keyboard=True,
)


# Keep Telegram's slash-command picker for actions that are not already
# reachable through the reply keyboard or its inline submenus.
# Older commands remain registered as handlers for existing clients/scripts.
def menu_commands() -> list[BotCommand]:
    return [
        BotCommand(command=cmd, description=label)
        for cmd, label in (
            ("start", "Главное меню"),
            ("help", "Помощь"),
            ("expenses", "Список расходов с ID"),
            ("delete_expense", "Удалить расход по ID"),
            ("clear_overrides", "Снять ручные корректировки"),
            ("backfill", "Собрать историю за диапазон"),
            ("audit", "Сверить продажи и выплаты"),
            ("cancel", "Отменить ввод"),
        )
    ]


def periods(prefix):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"{prefix}:{value}") for label, value in row]
            for row in [
                [("Сегодня", "today"), ("Вчера", "yesterday")],
                [("7 дней", "week"), ("30 дней", "month")],
                [("Всё время", "all")],
            ]
        ]
    )


class AdminOnly(BaseMiddleware):
    def __init__(self, admin_id):
        self.admin_id = admin_id

    async def __call__(self, handler, event, data):
        user = event.from_user
        message = event.message if isinstance(event, CallbackQuery) else event
        if not user or user.id != self.admin_id or not message or message.chat.type != "private":
            if isinstance(event, CallbackQuery):
                await event.answer("Нет доступа", show_alert=True)
            return
        return await handler(event, data)


class Entry(StatesGroup):
    expense = State()
    correction = State()
    choose_day = State()
    setting = State()


FIELDS = [
    ("playerok_expense", "Расходы Playerok на продвижение, ₽"),
    ("revenue", "Сумма продаж Playerok без возвратов, ₽ (может быть отрицательной)"),
    ("operation_count", "Количество учтённых операций (целое число)"),
    ("holdboost_expense", "Расходы HoldBoost, ₽"),
    ("extra_adjustment", "Дополнительные расходы, ₽, сверх уже добавленных через кнопку «➕ Расход»"),
]

HELP = (
    "<b>Управление аналитикой</b>\n"
    "<b>Кнопки меню</b>\n"
    "📊 Собрать отчёт — собрать вчерашний день\n"
    "🔄 Обновить — принудительно обновить вчерашний день, даже в режиме skip\n"
    "📈 Статистика — сегодня, вчера, 7 дней, 30 дней или всё время\n"
    "💰 Баланс — доступный баланс, продажи в процессе и заморозка\n"
    "➕ Расход — добавить расход\n"
    "✏️ Исправить день — пошагово исправить дневные суммы\n"
    "⚙️ Настройки — время отчёта, режим дубликатов, экспорт CSV\n"
    "⚠️ Ошибки — последние ошибки\n\n"
    "<b>Дополнительные команды</b>\n"
    "/start — открыть главное меню\n"
    "/help — помощь\n"
    "/report YYYY-MM-DD — собрать конкретный день с учётом режима дубликатов\n"
    "/refresh YYYY-MM-DD — принудительно пересобрать конкретный день\n"
    "/expenses [дата] — расходы с ID\n"
    "/delete_expense ID — удалить ошибочный расход\n"
    "/clear_overrides дата — убрать ручные корректировки\n"
    "/backfill начало конец — собрать до 31 дня истории\n"
    "/audit начало конец — сверить продажи и выплаты с API\n"
    "/cancel — отменить ввод\n\n"
    "Даты: YYYY-MM-DD. Неделя и месяц — последние 7 и 30 календарных дней, включая сегодня. "
    "Выручка — сумма продаж по данным Playerok без возвратов и повторного вычета комиссии. "
    "«Всё время» означает собранную историю. Сегодняшний отчёт предварительный."
)


def build_router(service, db, settings, reschedule):
    router = Router()
    router.message.outer_middleware(AdminOnly(settings.admin_id))
    router.callback_query.outer_middleware(AdminOnly(settings.admin_id))

    def parse_day(value=None):
        day = date.fromisoformat(value) if value else service.today() - timedelta(days=1)
        if day > service.today():
            raise ValueError("Нельзя собирать будущую дату")
        return day

    def args(message):
        return message.text.split(maxsplit=1)[1].strip() if len(message.text.split(maxsplit=1)) > 1 else ""

    def bounds(period):
        today = service.today()
        if period == "today":
            return today, today
        if period == "yesterday":
            return today - timedelta(days=1), today - timedelta(days=1)
        if period in {"week", "month"}:
            return today - timedelta(days=6 if period == "week" else 29), today
        if period == "all":
            return db.first_day() or today, today
        raise ValueError("Неизвестный период")

    active_stats = set()

    async def edit_period(message, text, *, buttons):
        try:
            await message.edit_text(text, reply_markup=periods("stats") if buttons else None)
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).casefold():
                raise

    async def show_period(message, period, *, edit_in_place=False):
        start, end = bounds(period)
        def render():
            if start == end and period in {"today", "yesterday"}:
                return daily_report(db, start)
            return period_report(db, start, end)

        if period == "today":
            if edit_in_place:
                await edit_period(message, render(), buttons=True)
            else:
                await message.answer(render())
            return

        # Don't hide the last saved report behind live API requests and retries.
        saved = render() + "\n\n⏳ Выше сохранённые данные. Проверяю обновления…"
        if edit_in_place:
            await edit_period(message, saved, buttons=False)
        else:
            progress = await message.answer(saved)
        if period == "yesterday":
            refreshed = not (await service.collect(start, force=True))["last_error"]
        else:
            refreshed = await service.refresh_period(start, end)
        result = render()
        if not refreshed:
            result += (
                "\n\n⚠️ Не удалось полностью обновить данные Playerok или HoldBoost. "
                "Выше доступные данные. Подробности: «⚠️ Ошибки»."
            )
        if edit_in_place:
            await edit_period(message, result, buttons=True)
        else:
            await progress.edit_text(result)

    async def question(message, state):
        data = await state.get_data()
        index = data["index"]
        key, label = FIELDS[index]
        row = db.get(data["day"])
        value = row["overrides"].get(key, 0) if key == "extra_adjustment" else row[key]
        current = (
            "нет данных" if value is None else (str(value) if key == "operation_count" else str(rub(value)))
        )
        await message.answer(
            f"{label}\nТекущее: {current}.\nОтправьте число или «-», чтобы оставить. /cancel — отмена."
        )

    async def start_fix(message, state, day):
        db.ensure(day)
        await state.set_state(Entry.correction)
        await state.set_data({"day": str(day), "index": 0, "values": {}})
        await message.answer(
            f"Корректировка {day}. Все суммы итоговые; дополнительная комиссия не вычитается."
        )
        await question(message, state)

    @router.message(CommandStart())
    async def start(message: Message, state: FSMContext):
        await state.clear()
        await message.answer("Выбери действие в меню.", reply_markup=MENU)

    @router.message(Command("help"))
    async def help_command(message: Message, state: FSMContext):
        await state.clear()
        await message.answer(HELP, reply_markup=MENU)

    @router.message(Command("cancel"))
    async def cancel(message: Message, state: FSMContext):
        await state.clear()
        await message.answer("Ввод отменён.", reply_markup=MENU)

    @router.message(Command("report", "refresh"))
    @router.message(F.text.in_({"📊 Собрать отчёт", "🔄 Обновить"}))
    async def collect(message: Message, state: FSMContext):
        await state.clear()
        try:
            day = parse_day(args(message) if message.text.startswith("/") else None)
            force = message.text.startswith("/refresh") or message.text == "🔄 Обновить"
            mode = db.setting("duplicate_mode", settings.duplicate_mode)
            await message.answer(
                f"Собираю {day}. Режим: {'принудительное обновление' if force else mode}. "
                "При сбое будут повторные попытки."
            )
            await service.collect(day, force=force)
            await message.answer(daily_report(db, day))
        except ValueError as exc:
            await message.answer(f"Ошибка: {escape(str(exc))}")

    @router.message(Command("today", "yesterday", "week", "month", "all"))
    async def stats_command(message: Message):
        await show_period(message, message.text.split()[0].split("@")[0][1:])

    @router.message(Command("stats"))
    @router.message(F.text == "📈 Статистика")
    async def stats_menu(message: Message):
        await message.answer("Выберите период:", reply_markup=periods("stats"))

    @router.callback_query(F.data.in_({"stats:today", "stats:yesterday", "stats:week", "stats:month", "stats:all"}))
    async def stats_callback(callback: CallbackQuery):
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer("Откройте «Статистику» заново")
            return
        key = (message.chat.id, message.message_id)
        if key in active_stats:
            await callback.answer("Отчёт ещё обновляется")
            return
        active_stats.add(key)
        try:
            await callback.answer()
            await show_period(message, callback.data.split(":", 1)[1], edit_in_place=True)
        finally:
            active_stats.discard(key)

    @router.message(Command("balance"))
    @router.message(F.text == "💰 Баланс")
    async def balance(message: Message):
        result, error = await service.retry("Playerok/balance", None, service.playerok.balance)
        if error:
            await message.answer("Не удалось получить баланс Playerok. Подробности: «⚠️ Ошибки».", reply_markup=MENU)
            return
        available, frozen, pending = result
        await message.answer(
            f"<b>💰 Текущий баланс Playerok</b>\n"
            f"💳 Доступно: <b>{amount(available)}</b>\n"
            f"❄️ В заморозке: <b>{amount(frozen)}</b>\n"
            f"⌛ В процессе: <b>{amount(pending, trim_whole=True)}</b>\n\n"
            f"Общий баланс: <b>{amount(available + frozen + pending)}</b>",
            reply_markup=MENU,
        )

    @router.message(Command("add_expense"))
    @router.message(F.text == "➕ Расход")
    async def expense_start(message: Message, state: FSMContext):
        await state.set_state(Entry.expense)
        await message.answer(
            "Введите: дата сумма категория [заметка]. Категорию из нескольких слов заключите "
            "в кавычки.\nПример: <code>2026-12-05 250 реклама баннер</code>\n/cancel — отмена."
        )

    @router.message(Command("expenses"))
    async def expenses(message: Message):
        try:
            day = parse_day(args(message))
            rows = db.expenses(day)
            text = "\n".join(
                f"#{r['id']} {escape(r['category'])}: {rub(r['amount'])} ₽ {escape(r['note'][:100])}"
                for r in rows[:10]
            )
            await message.answer(f"Последние расходы за {day}:\n{text}" if rows else "Расходов нет.")
        except ValueError as exc:
            await message.answer(escape(str(exc)))

    @router.message(Command("delete_expense"))
    async def delete_expense(message: Message):
        try:
            db.delete_expense(int(args(message)))
            await message.answer("Расход удалён, дневной итог пересчитан.")
        except ValueError as exc:
            await message.answer(f"Ошибка: {escape(str(exc))}. Формат: /delete_expense ID")

    @router.message(Command("fix"))
    @router.message(F.text == "✏️ Исправить день")
    async def fix(message: Message, state: FSMContext):
        try:
            if message.text == "✏️ Исправить день":
                await state.set_state(Entry.choose_day)
                await message.answer("Введите дату YYYY-MM-DD. /cancel — отмена.")
            else:
                await start_fix(message, state, parse_day(args(message)))
        except ValueError as exc:
            await message.answer(escape(str(exc)))

    @router.message(Command("clear_overrides"))
    async def clear_overrides(message: Message):
        try:
            if not args(message):
                raise ValueError("Укажите дату: /clear_overrides YYYY-MM-DD")
            day = parse_day(args(message))
            db.clear_overrides(day)
            await message.answer("Корректировки сняты.\n" + daily_report(db, day))
        except ValueError as exc:
            await message.answer(escape(str(exc)))

    @router.callback_query(F.data.startswith("fix:"))
    async def fix_callback(callback: CallbackQuery, state: FSMContext):
        await callback.answer()
        try:
            await start_fix(callback.message, state, parse_day(callback.data.split(":", 1)[1]))
        except ValueError as exc:
            await callback.message.answer(escape(str(exc)))

    def settings_text():
        return (
            f"<b>Настройки</b>\nЧасовой пояс: {escape(service.zone.key)}\n"
            f"Ежедневный отчёт: {db.setting('report_time', settings.report_time)}\n"
            f"Дубликаты: {db.setting('duplicate_mode', settings.duplicate_mode)}\n"
            f"Начало истории: {db.setting('initial_date', str(settings.initial_date or 'за 7 дней до первого запуска'))}\n"
            "Выберите кнопку, чтобы изменить время отчёта или режим дубликатов.\n"
            "Ключи API, адресат и часовой пояс задаются в .env с перезапуском сервиса. "
            "Ключи в чате не показываются."
        )

    @router.message(Command("settings"))
    @router.message(F.text == "⚙️ Настройки")
    async def settings_menu(message: Message):
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Время отчёта", callback_data="setting:report_time")],
                [InlineKeyboardButton(text="Режим дубликатов", callback_data="setting:duplicate_mode")],
                [InlineKeyboardButton(text="📤 Экспорт", callback_data="export:csv")],
            ]
        )
        await message.answer(settings_text(), reply_markup=keyboard)

    async def apply_setting(key, value):
        if key == "report_time":
            Settings.valid_time(value)
        elif key == "duplicate_mode":
            if value not in {"update", "skip"}:
                raise ValueError("Режим: update или skip")
        else:
            raise ValueError("Разрешены report_time и duplicate_mode")
        db.set_setting(key, value)
        reschedule()

    @router.message(Command("set"))
    async def set_command(message: Message):
        try:
            key, value = args(message).split()
            await apply_setting(key, value)
            await message.answer("Настройка сохранена.\n" + settings_text())
        except ValueError as exc:
            await message.answer(f"Ошибка: {escape(str(exc))}. Формат: /set ключ значение")

    @router.callback_query(F.data.startswith("setting:"))
    async def setting_start(callback: CallbackQuery, state: FSMContext):
        await callback.answer()
        key = callback.data.split(":")[1]
        await state.set_state(Entry.setting)
        await state.set_data({"key": key})
        await callback.message.answer(
            f"Введите {key}: {'HH:MM' if key == 'report_time' else 'update или skip'}. /cancel — отмена."
        )

    @router.message(Command("export"))
    async def export(message: Message):
        await message.answer_document(BufferedInputFile(db.export(), filename="daily-analytics.csv"))

    @router.callback_query(F.data == "export:csv", F.message.as_("message"))
    async def export_callback(callback: CallbackQuery, message: Message):
        await callback.answer()
        await export(message)

    @router.message(Command("errors"))
    @router.message(F.text == "⚠️ Ошибки")
    async def errors(message: Message):
        rows = db.errors()
        text = "\n\n".join(
            f"{escape(r['created_at'])} {escape(r['source'])} ({r['day'] or '—'})\n"
            f"{escape(r['message'][:200])}"
            for r in rows
        )
        await message.answer(text or "Ошибок пока нет.")

    @router.message(Command("audit"))
    async def audit(message: Message, state: FSMContext):
        await state.clear()
        try:
            first, last = args(message).split()
            start, end = parse_day(first), parse_day(last)
            if not 0 <= (end - start).days < 31:
                raise ValueError("Диапазон должен включать от 1 до 31 дня")
        except ValueError as exc:
            await message.answer(f"Ошибка: {escape(str(exc))}. Формат: /audit YYYY-MM-DD YYYY-MM-DD")
            return
        await message.answer(
            "Сверяю свежую историю продаж и выплат Playerok. Это может занять несколько минут."
        )
        async with service.lock:
            result, error = await service.retry(
                "Playerok/audit",
                start,
                lambda: service.playerok.audit(start, end, service.zone),
            )
            if error:
                await message.answer("Не удалось получить историю Playerok. Подробности: «⚠️ Ошибки».")
                return
            text = audit_report(result, db, start, end)
        await message.answer(text)

    @router.message(Command("backfill"))
    async def backfill(message: Message, state: FSMContext):
        await state.clear()
        try:
            first, last = args(message).split()
            start, end = parse_day(first), parse_day(last)
            if not 0 <= (end - start).days < 31:
                raise ValueError("Диапазон должен включать от 1 до 31 дня")
            await message.answer(f"Собираю историю {start} — {end}. Это может занять несколько минут.")
            day = start
            async with service.batch():
                while day <= end:
                    row = await service.collect(day)
                    if row["sync_status"] == "partial" or row["last_error"]:
                        await message.answer(
                            f"Загрузка остановлена на {day} из-за ошибки API. "
                            "После исправления продолжите с этой даты."
                        )
                        return
                    day += timedelta(days=1)
            await message.answer(period_report(db, start, end))
        except ValueError as exc:
            await message.answer(f"Ошибка: {escape(str(exc))}. Формат: /backfill YYYY-MM-DD YYYY-MM-DD")

    # State handlers follow commands so /cancel and navigation never become amounts.
    @router.message(Entry.expense, F.text)
    async def expense_input(message: Message, state: FSMContext):
        try:
            parts = shlex.split(message.text)
            if len(parts) < 3:
                raise ValueError("Введите дату, сумму и категорию")
            day = parse_day(parts[0])
            expense_id = db.add_expense(day, parts[2], money(parts[1]), " ".join(parts[3:]))
            await state.clear()
            await message.answer(
                f"Расход #{expense_id} сохранён.\n" + daily_report(db, day), reply_markup=MENU
            )
        except ValueError as exc:
            await message.answer(f"Ошибка: {escape(str(exc))}. Попробуйте ещё раз или /cancel.")

    @router.message(Entry.choose_day, F.text)
    async def day_input(message: Message, state: FSMContext):
        try:
            await start_fix(message, state, parse_day(message.text.strip()))
        except ValueError as exc:
            await message.answer(f"Ошибка: {escape(str(exc))}. Нужна дата YYYY-MM-DD.")

    @router.message(Entry.correction, F.text)
    async def correction_input(message: Message, state: FSMContext):
        data = await state.get_data()
        key = FIELDS[data["index"]][0]
        text = message.text.strip()
        values = data["values"]
        try:
            if text != "-":
                if key == "operation_count":
                    if not text.isascii() or not text.isdigit() or int(text) > 1_000_000_000:
                        raise ValueError("Нужно целое неотрицательное число")
                    value = str(int(text))
                else:
                    value = str(money(text))
                    if key != "revenue" and money(value) < 0:
                        raise ValueError("Расходы не могут быть отрицательными")
                values[key] = value
            index = data["index"] + 1
            if index < len(FIELDS):
                await state.update_data(index=index, values=values)
                await question(message, state)
            else:
                day = date.fromisoformat(data["day"])
                if values:
                    db.override(day, values)
                await state.clear()
                await message.answer("Ввод завершён.\n" + daily_report(db, day), reply_markup=MENU)
        except ValueError as exc:
            await message.answer(f"Ошибка: {escape(str(exc))}. Введите число, «-» или /cancel.")

    @router.message(Entry.setting, F.text)
    async def setting_input(message: Message, state: FSMContext):
        try:
            key = (await state.get_data())["key"]
            await apply_setting(key, message.text.strip())
            await state.clear()
            await message.answer("Настройка сохранена.\n" + settings_text())
        except ValueError as exc:
            await message.answer(f"Ошибка: {escape(str(exc))}. Попробуйте ещё раз или /cancel.")

    @router.message()
    async def unknown(message: Message):
        await message.answer("Выберите действие в меню или отправьте /help.", reply_markup=MENU)

    @router.errors()
    async def on_error(event):
        logger.error(
            "Telegram handler failed",
            exc_info=(type(event.exception), event.exception, event.exception.__traceback__),
        )
        text = service.redact(f"{type(event.exception).__name__}: {event.exception}")
        db.error("Telegram handler", text)
        await service.notify(
            "⚠️ Ошибка обработки команды. Подробности: «⚠️ Ошибки». "
            "Если вы заполняли форму, начните её заново кнопкой «✏️ Исправить день» или «➕ Расход».",
            admin=True,
        )
        return True

    return router
