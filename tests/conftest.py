from datetime import date
from types import SimpleNamespace as NS

import pytest

from salesbot.config import Settings
from salesbot.database import Database


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        telegram_bot_token="123456789:TEST_ONLY_TOKEN_NOT_REAL",
        admin_id=100,
        database_path=tmp_path / "db.sqlite3",
        retry_delay=0,
        playerok_token="test",
        holdboost_api_key="test",
        initial_date=date(2026, 12, 5),
    )


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "test.sqlite3")
    yield database
    database.close()


def transaction(
    id="t1",
    deal="d1",
    status="CONFIRMED",
    value="100",
    operation="SELL",
    created="2026-12-05T08:00:00Z",
    completed=None,
):
    return NS(
        id=id,
        operation=operation,
        status=status,
        value=value,
        created_at=created,
        completed_at=completed,
        props=NS(deal_id=deal),
    )
