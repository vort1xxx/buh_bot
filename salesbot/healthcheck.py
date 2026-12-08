"""Read-only installation checks. Errors shown to the terminal contain no API payloads."""

import httpx
from aiogram import Bot
from aiogram.exceptions import TelegramUnauthorizedError

from salesbot.integrations.playerok import PlayerokClient


class ConnectionCheckError(RuntimeError):
    def __init__(self, message, *, can_try_proxy=False):
        super().__init__(message)
        self.can_try_proxy = can_try_proxy


async def check_telegram(settings):
    bot = Bot(settings.telegram_bot_token.get_secret_value())
    try:
        await bot.get_me(request_timeout=min(settings.request_timeout, 15))
    except TelegramUnauthorizedError:
        raise ConnectionCheckError("Неверный или отозванный токен Telegram-бота.") from None
    except Exception:
        raise ConnectionCheckError("Не удалось обратиться к Telegram. Проверьте сеть и токен бота.") from None
    finally:
        await bot.session.close()


def playerok_error(exc):
    # The pinned SDK exposes these exception names and error_code/status_code fields.
    name = type(exc).__name__
    code = str(getattr(exc, "error_code", "")).upper()
    status = getattr(exc, "status_code", None)
    if (
        name == "UnauthorizedError"
        or status == 401
        or code in {"UNAUTHENTICATED", "UNAUTHORIZED", "AUTHENTICATION"}
    ):
        return ConnectionCheckError(
            "Playerok отклонил авторизацию. Обновите токен или cookies авторизованной сессии."
        )
    if status == 429:
        return ConnectionCheckError("Playerok ограничил частоту запросов. Подождите и повторите установку.")
    if (
        name in {"BotCheckDetectedException", "RequestSendingError"}
        or status == 403
        or isinstance(exc, (ConnectionError, TimeoutError))
    ):
        return ConnectionCheckError(
            "Playerok недоступен: сетевая ошибка или защита от ботов.", can_try_proxy=True
        )
    return ConnectionCheckError(
        f"Не удалось прочитать операции Playerok ({name}). Проверьте настройки и доступность API."
    )


async def check_playerok(settings):
    # Avoid downloading the entire history during installation. The SDK can retry each request.
    probe_settings = settings.model_copy(update={"request_timeout": min(settings.request_timeout, 10)})
    try:
        cookies = await PlayerokClient(probe_settings).check_connection()
        if cookies:
            return {
                "PLAYEROK_COOKIES": "; ".join(f"{name}={value}" for name, value in cookies.items() if value)
            }
    except Exception as exc:
        raise playerok_error(exc) from None


async def check_holdboost(settings):
    try:
        async with httpx.AsyncClient(timeout=min(settings.request_timeout, 15)) as client:
            response = await client.get(
                settings.holdboost_base_url + "/v1/external/profile",
                headers={"X-API-Key": settings.holdboost_api_key.get_secret_value()},
            )
            response.raise_for_status()
            if not isinstance(response.json(), dict) or not response.json().get("userId"):
                raise ConnectionCheckError("HoldBoost вернул неожиданный формат профиля.")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {401, 403}:
            raise ConnectionCheckError(
                "HoldBoost отклонил API-ключ. Проверьте ключ и разрешение на чтение."
            ) from None
        raise ConnectionCheckError(
            f"HoldBoost временно недоступен (HTTP {exc.response.status_code})."
        ) from None
    except (httpx.RequestError, ValueError):
        raise ConnectionCheckError(
            "Не удалось получить профиль HoldBoost. Проверьте сеть и адрес API."
        ) from None
