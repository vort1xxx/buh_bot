from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram.exceptions import TelegramNetworkError, TelegramUnauthorizedError
from aiogram.methods import GetMe

from salesbot.healthcheck import (
    ConnectionCheckError,
    check_holdboost,
    check_playerok,
    check_telegram,
    playerok_error,
)
from salesbot.telegram_transport import create_bot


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


async def test_playerok_missing_file_diagnostic_shows_filename_without_asking_for_proxy(
    settings, monkeypatch
):
    error = FileNotFoundError(2, "No such file or directory", "/venv/site-packages/playerokapi/cacert.pem")
    probe = AsyncMock(side_effect=error)
    monkeypatch.setattr("salesbot.healthcheck.PlayerokClient", lambda _: NS(check_connection=probe))
    with pytest.raises(ConnectionCheckError) as caught:
        await check_playerok(settings)
    assert "cacert.pem" in str(caught.value)
    assert caught.value.can_try_proxy is False


async def test_telegram_probe_reports_invalid_token_and_closes_session(settings, monkeypatch):
    bot = NS(
        get_me=AsyncMock(side_effect=TelegramUnauthorizedError(method=GetMe(), message="Unauthorized")),
        session=NS(close=AsyncMock()),
    )
    monkeypatch.setattr("salesbot.healthcheck.create_bot", lambda config: bot)
    with pytest.raises(ConnectionCheckError, match="токен Telegram"):
        await check_telegram(settings)
    bot.session.close.assert_awaited_once()


@pytest.mark.parametrize(
    "message,proxy_allowed,expected",
    [
        ("Request timeout error", True, "TelegramNetworkError"),
        ("Cannot resolve host api.telegram.org", True, "Cannot resolve host"),
        ("SSLCertVerificationError: CERTIFICATE_VERIFY_FAILED", False, "ca-certificates"),
    ],
)
async def test_telegram_network_failure_shows_reason_and_decides_whether_to_offer_proxy(
    settings, monkeypatch, message, proxy_allowed, expected
):
    bot = NS(
        get_me=AsyncMock(side_effect=TelegramNetworkError(method=GetMe(), message=message)),
        session=NS(close=AsyncMock()),
    )
    monkeypatch.setattr("salesbot.healthcheck.create_bot", lambda config: bot)
    with pytest.raises(ConnectionCheckError) as caught:
        await check_telegram(settings)
    assert expected in str(caught.value)
    assert caught.value.can_try_proxy is proxy_allowed
    bot.session.close.assert_awaited_once()


async def test_telegram_unexpected_error_is_not_hidden_or_misclassified_as_network_failure(
    settings, monkeypatch
):
    bot = NS(get_me=AsyncMock(side_effect=TypeError("Unexpected parameter")), session=NS(close=AsyncMock()))
    monkeypatch.setattr("salesbot.healthcheck.create_bot", lambda config: bot)
    with pytest.raises(ConnectionCheckError, match="TypeError: Unexpected parameter") as caught:
        await check_telegram(settings)
    assert caught.value.can_try_proxy is False


async def test_telegram_diagnostic_redacts_token_and_proxy_credentials(settings, monkeypatch):
    message = (
        f"Cannot request https://api.telegram.org/bot{settings.telegram_bot_token.get_secret_value()}/getMe "
        "via http://private-user:private-password@192.0.2.10:8080"
    )
    bot = NS(
        get_me=AsyncMock(side_effect=TelegramNetworkError(method=GetMe(), message=message)),
        session=NS(close=AsyncMock()),
    )
    monkeypatch.setattr("salesbot.healthcheck.create_bot", lambda config: bot)
    with pytest.raises(ConnectionCheckError) as caught:
        await check_telegram(settings)
    detail = str(caught.value)
    assert "TEST_ONLY_TOKEN" not in detail
    assert "private-password" not in detail
    assert "private-user" not in detail


async def test_telegram_proxy_is_configured_in_shared_runtime_transport(settings):
    from pydantic import SecretStr

    settings.telegram_proxy = SecretStr("http://user:password@192.0.2.10:8080")
    bot = create_bot(settings)
    try:
        assert bot.session.proxy == settings.telegram_proxy.get_secret_value()
    finally:
        await bot.session.close()


@pytest.mark.parametrize(
    "status,payload,success",
    [
        (200, {"items": [], "total": 0}, True),
        (200, {"success": True, "data": {"items": [], "total": 0}}, True),
        (200, {"result": {"items": [{"id": "order"}], "total": 1}}, True),
        (200, {"success": False, "error": {"message": "private error"}}, False),
        (200, {"success": True, "data": {"balance": 100}}, False),
        (200, {"error": "not a profile"}, False),
        (401, {}, False),
        (403, {}, False),
        (503, {}, False),
    ],
)
async def test_holdboost_probe_requires_access_to_order_data(settings, monkeypatch, status, payload, success):
    real_client = httpx.AsyncClient

    def respond(request):
        assert request.url.path == "/v1/external/orders"
        assert request.url.params["limit"] == "1"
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
