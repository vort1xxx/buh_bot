import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendDocument, SendMessage, SetMyCommands
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User

from salesbot.domain import HoldboostDay, PlayerokDay
from salesbot.service import AnalyticsService
from salesbot.telegram import MENU, build_router, menu_commands


class LocalSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, (AnswerCallbackQuery, SetMyCommands)):
            return True
        return Message.model_validate(
            {
                "message_id": getattr(method, "message_id", None) or len(self.calls),
                "date": datetime.now(UTC),
                "chat": {"id": method.chat_id, "type": "private"},
                "text": getattr(method, "text", None),
            },
            context={"bot": bot},
        )

    async def stream_content(self, *args, **kwargs):
        yield b""


@pytest.fixture
def telegram(settings, db):
    session = LocalSession()
    bot = Bot(settings.telegram_bot_token.get_secret_value(), session=session)
    dispatcher = Dispatcher()
    p, h = AsyncMock(), AsyncMock()
    p.collect.return_value, h.collect.return_value = PlayerokDay(), HoldboostDay()
    service = AnalyticsService(settings, db, p, h, AsyncMock())
    session.service = service
    dispatcher.include_router(build_router(service, db, settings, lambda: None))

    async def send(text, user_id=100, chat_type="private"):
        command = text.split()[0]
        entities = (
            [MessageEntity(type="bot_command", offset=0, length=len(command))] if text.startswith("/") else []
        )
        message = Message(
            message_id=len(session.calls) + 1,
            date=datetime.now(UTC),
            chat=Chat(id=user_id, type=chat_type),
            from_user=User(id=user_id, is_bot=False, first_name="Test"),
            text=text,
            entities=entities,
        )
        await dispatcher.feed_update(bot, Update(update_id=len(session.calls) + 1, message=message))
        return [getattr(call, "text", "") for call in session.calls]

    async def click(data, user_id=100, chat_type="private", message_id=1):
        menu_message = Message(
            message_id=message_id,
            date=datetime.now(UTC),
            chat=Chat(id=100, type=chat_type),
        )
        query = CallbackQuery(
            id="settings-callback",
            from_user=User(id=user_id, is_bot=False, first_name="Test"),
            chat_instance="settings-test",
            message=menu_message,
            data=data,
        )
        await dispatcher.feed_update(bot, Update(update_id=len(session.calls) + 1, callback_query=query))

    session.click = click
    return send, session


async def test_unauthorized_user_and_group_commands_have_no_access(telegram):
    send, session = telegram
    await send("/settings", user_id=999)
    await send("/settings", chat_type="group")
    assert session.calls == []
    await send("/settings")
    assert len(session.calls) == 1


async def test_manual_expense_flow_and_cancel(telegram, db):
    send, session = telegram
    await send("/add_expense")
    await send('2026-12-05 25.50 "другая реклама" баннер')
    assert db.get("2026-12-05")["extra_expense"] == 2550
    assert db.expenses("2026-12-05")[0]["category"] == "другая реклама"
    await send("/add_expense")
    await send("/cancel")
    await send("2026-12-05 100 реклама")
    assert db.get("2026-12-05")["extra_expense"] == 2550


async def test_recovery_wizard_stores_final_net_without_second_commission(telegram, db):
    send, session = telegram
    await send("/fix 2026-12-05")
    for answer in ("10", "-100", "2", "20", "0"):
        await send(answer)
    row = db.get("2026-12-05")
    assert row["revenue"] == -10000
    assert row["net_profit"] == -13000
    assert row["sync_status"] == "manual"


async def test_settings_edit_and_invalid_input(telegram, db):
    send, session = telegram
    await send("/set report_time 15:30")
    assert db.setting("report_time") == "15:30"
    await send("/set report_time 99:99")
    assert db.setting("report_time") == "15:30"
    await send("/set duplicate_mode skip")
    assert db.setting("duplicate_mode") == "skip"


async def test_audit_command_is_read_only_and_admin_only(telegram, db):
    from salesbot.playerok_audit import audit_history
    from tests.conftest import transaction

    send, session = telegram
    session.service.today = lambda: date(2026, 12, 13)
    session.service.playerok.audit.return_value = audit_history(
        [transaction(value="1107")], date(2026, 12, 1), date(2026, 12, 13), session.service.zone
    )
    await send("/audit 2026-12-01 2026-12-13", user_id=999)
    await send("/audit 2026-12-01 2026-12-13", chat_type="group")
    session.service.playerok.audit.assert_not_awaited()
    texts = await send("/audit 2026-12-01 2026-12-13")
    assert "1 107.00 ₽" in texts[-1]
    assert db.first_day() is None
    session.service.playerok.collect.assert_not_awaited()


async def test_audit_errors_never_present_a_zero_revenue_report(telegram):
    send, session = telegram
    session.service.today = lambda: date(2026, 12, 13)
    session.service.playerok.audit.side_effect = RuntimeError("network unavailable")
    texts = await send("/audit 2026-12-01 2026-12-13")
    assert "Не удалось получить историю" in texts[-1]
    assert session.service.playerok.audit.await_count == 5


async def test_audit_rejects_an_invalid_range_before_calling_api(telegram):
    send, session = telegram
    await send("/audit 2026-12-02 2026-12-01")
    await send("/audit 2026-10-01 2026-12-01")
    session.service.playerok.audit.assert_not_awaited()


async def test_sales_repriced_without_changing_expenses(telegram, db):
    send, session = telegram
    service = session.service
    day = date(2026, 12, 11)
    service.today = lambda: date(2026, 12, 13)
    db.save_sources(day, PlayerokDay(Decimal("940"), 1, Decimal("10")), HoldboostDay(Decimal("50")))
    db.add_expense(day, "реклама", "15.25")
    db.mark_notified(day)
    service.playerok.collect_days.return_value = {
        date(2026, 12, 12): PlayerokDay(),
        day: PlayerokDay(Decimal("1000"), 1),
        service.today(): PlayerokDay(),
    }
    text = (await send("/all"))[-1]
    assert "Выручка: 1 000.00 ₽" in text
    assert "Прибыль: 887.76 ₽" in text
    assert db.get(day)["notified_at"]
    assert db.get(day)["revenue"] == 100000
    service.playerok.collect_days.return_value[day] = PlayerokDay(refund_count=1)
    assert "Прибыль: -75.25 ₽" in (await send("/all"))[-1]


@pytest.mark.parametrize("command", ["/yesterday", "/all"])
async def test_yesterday_refreshes_late_holdboost_orders_even_without_sales(telegram, db, command):
    send, session = telegram
    service = session.service
    yesterday, today = date(2026, 12, 13), date(2026, 12, 14)
    service.today = lambda: today
    db.set_setting("duplicate_mode", "skip")
    db.save_sources(yesterday, PlayerokDay(), HoldboostDay())
    service.playerok.collect_days.return_value = {yesterday: PlayerokDay(), today: PlayerokDay()}
    service.holdboost.collect.side_effect = lambda day, zone: (
        HoldboostDay(Decimal("125.50"), 2) if day == yesterday else HoldboostDay()
    )
    text = (await send(command))[-1]
    assert "HoldBoost: 125.50 ₽" in text
    assert db.get(yesterday)["holdboost_completed"] == 2
    assert db.get(yesterday)["net_profit"] == -12550
    assert db.get(yesterday)["notified_at"] is None


async def test_balance_is_in_menu_and_refreshes_in_private_without_changing_reports(telegram, db):
    send, session = telegram
    balance = session.service.playerok.balance
    balance.side_effect = [(253, 108055, 432100), (1, 0, 1225)]
    await send("/balance", user_id=999)
    await send("💰 Баланс", chat_type="group")
    balance.assert_not_awaited()

    texts = await send("/start")
    assert "/balance" not in texts[-1]
    assert session.calls[-1].reply_markup.keyboard[1][1].text == "💰 Баланс"

    day = date(2026, 12, 5)
    db.save_sources(day, PlayerokDay(Decimal("94"), 1), HoldboostDay())
    before = db.get(day)
    text = (await send("💰 Баланс"))[-1]
    assert "Доступно: <b>2.53 ₽</b>" in text
    assert "Общий баланс: <b>5 404.08 ₽</b>" in text
    assert "В заморозке: <b>1 080.55 ₽</b>" in text
    assert "В процессе: <b>4 321 ₽</b>" in text
    text = (await send("/balance"))[-1]
    assert "В заморозке: <b>0.00 ₽</b>" in text
    assert "В процессе: <b>12.25 ₽</b>" in text
    assert "Общий баланс: <b>12.26 ₽</b>" in text
    assert db.get(day) == before
    session.service.playerok.collect.assert_not_awaited()
    session.service.holdboost.collect.assert_not_awaited()


async def test_unavailable_balance_does_not_display_zero(telegram):
    send, session = telegram
    session.service.playerok.balance.side_effect = RuntimeError("unavailable")
    text = (await send("/balance"))[-1]
    assert "Не удалось получить баланс" in text
    assert "₽" not in text


async def test_csv_export_is_in_settings_not_in_the_main_menu(telegram, db):
    send, session = telegram
    await send("/start")
    assert all(
        button.text != "📤 Экспорт"
        for row in session.calls[-1].reply_markup.keyboard
        for button in row
    )

    await send("⚙️ Настройки")
    menu = session.calls[-1].reply_markup.inline_keyboard
    export = next(button for row in menu for button in row if button.text == "📤 Экспорт")

    await session.click(export.callback_data, user_id=999)
    await session.click(export.callback_data, chat_type="group")
    assert not any(isinstance(call, SendDocument) for call in session.calls)

    await session.click(export.callback_data)
    ack, document = session.calls[-2:]
    assert isinstance(ack, AnswerCallbackQuery)
    assert isinstance(document, SendDocument)
    assert document.document.filename == "daily-analytics.csv"
    assert document.document.data == db.export()

    await send("/export")
    assert isinstance(session.calls[-1], SendDocument)
    assert session.calls[-1].document.data == db.export()



async def test_start_shows_the_keyboard_without_help_and_help_command_still_works(telegram):
    send, session = telegram
    assert (await send("/start")) == ["Выбери действие в меню."]
    assert all(
        "Помощь" not in button.text
        for row in session.calls[-1].reply_markup.keyboard
        for button in row
    )
    help_text = (await send("/help"))[-1]
    assert all(button.text in help_text for row in MENU.keyboard for button in row)
    assert all(f"/{command.command}" in help_text for command in menu_commands())
    for redundant in (
        "today", "yesterday", "week", "month", "all", "stats", "balance",
        "add_expense", "fix", "settings", "set", "export", "errors",
    ):
        import re
        assert not re.search(rf"/{redundant}\b", help_text)
    assert "/report YYYY-MM-DD" in help_text
    assert "/refresh YYYY-MM-DD" in help_text


async def test_startup_replaces_telegram_command_picker_without_button_duplicates(settings, monkeypatch):
    from salesbot import main

    session = LocalSession()
    bot = Bot(settings.telegram_bot_token.get_secret_value(), session=session)
    monkeypatch.setattr(main, "Settings", lambda: settings)
    monkeypatch.setattr(main, "configure_logging", lambda _: str)
    monkeypatch.setattr(main, "create_bot", lambda *args, **kwargs: bot)
    monkeypatch.setattr(main, "HoldboostClient", lambda _: AsyncMock())
    monkeypatch.setattr(main, "PlayerokClient", lambda _: AsyncMock())
    monkeypatch.setattr(main.AnalyticsService, "startup", AsyncMock())
    monkeypatch.setattr(main.Dispatcher, "start_polling", AsyncMock())
    monkeypatch.setattr(main.os, "umask", lambda _: None)
    monkeypatch.setattr("sys.argv", ["sales-bot"])

    await main.main()
    registrations = [call for call in session.calls if isinstance(call, SetMyCommands)]
    assert len(registrations) == 1
    assert registrations[0].scope is None
    assert registrations[0].language_code is None
    assert [command.command for command in registrations[0].commands] == [
        "start", "help", "expenses", "delete_expense", "clear_overrides", "backfill", "audit", "cancel"
    ]


@pytest.mark.parametrize(("label", "force"), [("📊 Собрать отчёт", False), ("🔄 Обновить", True)])
async def test_collect_buttons_work_without_slash_command_picker(telegram, label, force):
    send, session = telegram
    service = session.service
    service.today = lambda: date(2026, 12, 14)
    service.collect = AsyncMock()
    await send(label)
    service.collect.assert_awaited_once_with(date(2026, 12, 13), force=force)


async def test_expense_fix_settings_and_error_buttons_still_work(telegram, db):
    send, session = telegram
    await send("➕ Расход")
    await send("2026-12-05 25 реклама")
    assert db.get("2026-12-05")["extra_expense"] == 2500

    await send("✏️ Исправить день")
    await send("2026-12-05")
    for value in ("10", "100", "2", "20", "0"):
        await send(value)
    assert db.get("2026-12-05")["revenue"] == 10000

    await send("⚙️ Настройки")
    await session.click("setting:report_time")
    await send("15:45")
    assert db.setting("report_time") == "15:45"
    await send("⚙️ Настройки")
    await session.click("setting:duplicate_mode")
    await send("skip")
    assert db.setting("duplicate_mode") == "skip"
    assert (await send("⚠️ Ошибки"))[-1] == "Ошибок пока нет."


async def test_stats_button_shows_saved_report_before_refresh_and_edits_it(telegram, db):
    send, session = telegram
    service = session.service
    yesterday, today = date(2026, 12, 13), date(2026, 12, 14)
    service.today = lambda: today
    db.save_sources(yesterday, PlayerokDay(Decimal("94"), 1), HoldboostDay())
    started, release = asyncio.Event(), asyncio.Event()

    async def read(days, zone):
        started.set()
        await release.wait()
        return {day: PlayerokDay(Decimal("105"), 1) if day == yesterday else PlayerokDay() for day in days}

    service.playerok.collect_days.side_effect = read
    service.playerok.collect.side_effect = lambda day, zone: (
        PlayerokDay(Decimal("105"), 1) if day == yesterday else PlayerokDay()
    )
    await send("📈 Статистика")
    week = next(
        button for row in session.calls[-1].reply_markup.inline_keyboard for button in row
        if button.text == "7 дней"
    )
    menu_id = len(session.calls)
    task = asyncio.create_task(session.click(week.callback_data, message_id=menu_id))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert isinstance(session.calls[-2], AnswerCallbackQuery)
        assert "Выручка: 94.00 ₽" in session.calls[-1].text
        assert "Проверяю обновления" in session.calls[-1].text
        initial_edit = session.calls[-1]
        assert isinstance(initial_edit, EditMessageText)
        assert initial_edit.message_id == menu_id
        assert initial_edit.reply_markup is None
        await session.click("stats:month", message_id=menu_id)
        assert isinstance(session.calls[-1], AnswerCallbackQuery)
        assert "ещё обновляется" in session.calls[-1].text
    finally:
        release.set()
        await task
    edit = session.calls[-1]
    assert isinstance(edit, EditMessageText)
    assert edit.message_id == menu_id
    assert edit.reply_markup == session.calls[menu_id - 1].reply_markup
    assert "Выручка: 105.00 ₽" in edit.text
    assert "Проверяю обновления" not in edit.text
    assert not any(isinstance(call, SendMessage) for call in session.calls[menu_id:])


async def test_stats_today_edits_original_period_picker(telegram, db):
    send, session = telegram
    service = session.service
    today = date(2026, 12, 14)
    service.today = lambda: today
    db.save_sources(today, PlayerokDay(Decimal("94"), 1), HoldboostDay())
    await send("/stats")
    buttons = session.calls[-1].reply_markup
    menu_id = len(session.calls)
    await session.click("stats:today", message_id=menu_id)
    ack, edit = session.calls[menu_id:]
    assert isinstance(ack, AnswerCallbackQuery)
    assert isinstance(edit, EditMessageText)
    assert edit.message_id == menu_id
    assert edit.reply_markup == buttons
    assert "Итоговая выручка: <b>94.00 ₽</b>" in edit.text
    service.playerok.collect.assert_not_awaited()


async def test_stats_callback_keeps_buttons_and_same_message_on_refresh_failure(telegram):
    send, session = telegram
    session.service.today = lambda: date(2026, 12, 14)
    session.service.playerok.collect_days.side_effect = RuntimeError("unavailable")
    await send("/stats")
    buttons = session.calls[-1].reply_markup
    menu_id = len(session.calls)
    await session.click("stats:month", message_id=menu_id)
    ack, first, last = session.calls[menu_id:]
    assert isinstance(ack, AnswerCallbackQuery)
    assert all(isinstance(edit, EditMessageText) and edit.message_id == menu_id for edit in (first, last))
    assert "Не удалось полностью обновить" in last.text
    assert last.reply_markup == buttons


@pytest.mark.parametrize("has_saved", [True, False])
async def test_stats_keeps_available_data_when_source_fails(telegram, db, has_saved):
    send, session = telegram
    service = session.service
    today = date(2026, 12, 14)
    service.today = lambda: today
    if has_saved:
        db.save_sources(today, PlayerokDay(Decimal("94"), 1), HoldboostDay())
    service.playerok.collect_days.side_effect = RuntimeError("unavailable")
    text = (await send("/month"))[-1]
    assert "Не удалось полностью обновить" in text
    assert "⚠️ Ошибки" in text
    if has_saved:
        assert "Выручка: 94.00 ₽" in text
    else:
        assert "ещё нет записей" in text
        assert "₽" not in text


@pytest.mark.parametrize(
    ("values", "daily_expected", "period_expected"),
    [
        ([10000, 5000], "96.00", "144.00"),
        ([10000, -7000], "96.00", "28.80"),
        ([10000, -10000], "96.00", "0.00"),
        ([10000, -11000], "96.00", "-10.00"),
        ([-7000], "-70.00", "-70.00"),
        ([0], "0.00", "0.00"),
        ([None], "нет данных", "нет данных"),
    ],
)
def test_reports_apply_sbp_only_to_positive_period_profit(values, daily_expected, period_expected):
    from unittest.mock import Mock

    from salesbot.reports import daily_report, period_report

    day = date(2026, 12, 18)
    rows = [
        dict(
            revenue=20000, operation_count=1, playerok_expense=0, holdboost_expense=0,
            holdboost_completed=0, extra_expense=0, net_profit=value, sync_status="ok",
            playerok_status="ok", holdboost_status="ok",
        )
        for value in values
    ]
    db = Mock()
    db.get.side_effect = [rows[0], None]
    db.rows.return_value = rows
    unit = "" if daily_expected == "нет данных" else " ₽"
    assert f"Чистая прибыль: {daily_expected}{unit}</b>" in daily_report(db, day)
    assert f"Прибыль: {period_expected}{unit}</b>" in period_report(db, day, day)
    assert [row["net_profit"] for row in rows] == values
