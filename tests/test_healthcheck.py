from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.methods import GetMe

from salesbot.healthcheck import (
    ConnectionCheckError,
    check_holdboost,
    check_playerok,
    check_telegram,
    playerok_error,
)


@pytest.mark.parametrize(
    "name,status,code,needs_proxy",
    [
        ("BotCheckDetectedException", None, "", True),
        ("RequestSendingError", None, "", True),
        ("RequestFailedError", 403, "", True),
        ("RequestFailedError", 401, "", False),
        ("UnauthorizedError", None, "", False),
        ("RequestPlayerokError", None, "UNAUTHENTICATED", False),
        ("RequestFailedError", 429, "", False),
        ("RequestFailedError", 500, "", False),
        ("OSError", None, "", False),
    ],
)
def test_playerok_proxy_decision_distinguishes_auth_limits_and_missing_native_library(
    name, status, code, needs_proxy
):
    error = type(name, (Exception,), {})("private-token-must-not-be-printed")
    error.status_code, error.error_code = status, code
    result = playerok_error(error)
    assert result.can_try_proxy is needs_proxy
    assert "private-token" not in str(result)


async def test_playerok_check_returns_refreshed_cookies_without_loading_daily_history(settings, monkeypatch):
    probe = AsyncMock(return_value={"access": "updated", "refresh": "rotated"})

    def client(config):
        assert config.request_timeout <= 10
        return NS(check_connection=probe)

    monkeypatch.setattr("salesbot.healthcheck.PlayerokClient", client)
    result = await check_playerok(settings)
    assert result == {"PLAYEROK_COOKIES": "access=updated; refresh=rotated"}
    probe.assert_awaited_once_with()


async def test_telegram_probe_reports_invalid_token_and_closes_session(settings, monkeypatch):
    bot = NS(
        get_me=AsyncMock(side_effect=TelegramUnauthorizedError(method=GetMe(), message="Unauthorized")),
        session=NS(close=AsyncMock()),
    )
    monkeypatch.setattr("salesbot.healthcheck.Bot", lambda token: bot)
    with pytest.raises(ConnectionCheckError, match="токен Telegram"):
        await check_telegram(settings)
    bot.session.close.assert_awaited_once()


@pytest.mark.parametrize(
    "status,payload,success",
    [
        (200, {"userId": "account"}, True),
        (200, {"error": "not a profile"}, False),
        (401, {}, False),
        (403, {}, False),
        (503, {}, False),
    ],
)
async def test_holdboost_probe_requires_access_to_real_profile(
    settings, monkeypatch, status, payload, success
):
    real_client = httpx.AsyncClient

    def respond(request):
        assert request.url.path == "/v1/external/profile"
        assert request.headers["X-API-Key"] == settings.holdboost_api_key.get_secret_value()
        return httpx.Response(status, json=payload)

    monkeypatch.setattr(
        "salesbot.healthcheck.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    if success:
        await check_holdboost(settings)
    else:
        with pytest.raises(ConnectionCheckError):
            await check_holdboost(settings)
