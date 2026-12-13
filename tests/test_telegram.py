from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery
from aiogram.types import Chat, Message, MessageEntity, Update, User

from salesbot.domain import HoldboostDay, PlayerokBalance, PlayerokDay
from salesbot.service import AnalyticsService
from salesbot.telegram import build_router


class LocalSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, AnswerCallbackQuery):
            return True
        return Message(
            message_id=len(self.calls),
            date=datetime.now(UTC),
            chat=Chat(id=method.chat_id, type="private"),
            text=getattr(method, "text", None),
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
    assert "1 040.58 ₽" in texts[-1]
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


async def test_current_stats_add_payouts_to_balance_without_fee_and_preserve_daily_sales(telegram, db):
    send, session = telegram
    start, end = date(2026, 12, 1), date(2026, 12, 13)
    session.service.today = lambda: end
    db.save_sources(start, PlayerokDay(Decimal("940"), 1, Decimal("10")), HoldboostDay(Decimal("50")))
    db.add_expense(start, "реклама", "15.25")
    lookup = session.service.playerok.balance_and_payouts
    lookup.return_value = PlayerokBalance(Decimal("3000.25"), Decimal("500"))
    text = (await send("/all"))[-1]
    lookup.assert_awaited_once_with(start, end, session.service.zone)
    assert "Выручка: 3 500.25 ₽" in text
    assert "Прибыль: 3 425.00 ₽" in text
    assert "6%" not in text
    assert text.count("Выручка") == 1
    assert db.get(start)["revenue"] == 94000
    assert db.get(start)["net_profit"] == 86475
    await send("/yesterday")
    assert lookup.await_count == 1
    lookup.side_effect = RuntimeError("unavailable")
    fallback = (await send("/all"))[-1]
    assert "Не удалось получить остаток" in fallback
    assert "Выручка: нет данных" in fallback
    assert "Прибыль: нет данных" in fallback


async def test_week_and_backfill_use_balance_only_for_summaries_ending_today(telegram):
    send, session = telegram
    service = session.service
    service.today = lambda: date(2026, 12, 13)
    service.playerok.collect.return_value = PlayerokDay(Decimal("94"), 1)
    lookup = service.playerok.balance_and_payouts
    lookup.return_value = PlayerokBalance(Decimal("0"), Decimal("100"))

    historical = (await send("/backfill 2026-12-11 2026-12-12"))[-1]
    assert "Выручка (−6%): 188.00 ₽" in historical
    lookup.assert_not_awaited()
    current = (await send("/backfill 2026-12-12 2026-12-13"))[-1]
    assert "Выручка: 100.00 ₽" in current
    lookup.assert_awaited_once_with(date(2026, 12, 12), service.today(), service.zone)
    week = (await send("/week"))[-1]
    assert "Прибыль: 100.00 ₽" in week
    lookup.assert_awaited_with(date(2026, 12, 7), service.today(), service.zone)
    today = (await send("/today"))[-1]
    assert "Итоговая выручка (−6%): <b>94.00 ₽" in today
    assert lookup.await_count == 2
