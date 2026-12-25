"""Read-only installation checks. Errors shown to the terminal contain no API payloads."""

import re

import httpx
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from pydantic import SecretStr

from salesbot.integrations.holdboost import HoldboostClient, HoldboostResponseError
from salesbot.integrations.playerok import PlayerokClient
from salesbot.logging_setup import Redactor
from salesbot.playerok_assets import PlayerokAssetsError
from salesbot.telegram_transport import create_bot


class ConnectionCheckError(RuntimeError):
    def __init__(self, message, *, can_try_proxy=False):
        super().__init__(message)
        self.can_try_proxy = can_try_proxy


def safe_error(settings, exc):
    secrets = [value.get_secret_value() for value in vars(settings).values() if isinstance(value, SecretStr)]
    secrets.extend(settings.holdboost_keys)
    cause = exc.__cause__ or exc.__context__
    detail = f"{type(exc).__name__}: {exc}"
    if cause is not None and cause is not exc:
        detail += f"; {type(cause).__name__}: {cause}"
    detail = Redactor(secrets)(detail)
    detail = re.sub(r"(https?://)[^/\s@]+@", r"\1[REDACTED]@", detail)
    return detail.replace("\n", " ")[:700]


async def check_telegram(settings):
    bot = None
    try:
        bot = create_bot(settings)
        await bot.get_me(request_timeout=min(settings.request_timeout, 15))
    except TelegramUnauthorizedError:
        raise ConnectionCheckError("Неверный или отозванный токен Telegram-бота.") from None
    except TelegramForbiddenError:
        if settings.telegram_api_url.get_secret_value():
            raise ConnectionCheckError(
                "Telegram API Worker отклонил запрос (403). Проверьте секрет BOT_TOKEN своего Worker.",
                can_try_proxy=True,
            ) from None
        raise ConnectionCheckError("Telegram отклонил доступ к боту (403). Проверьте токен.") from None
    except TelegramNotFound:
        if settings.telegram_api_url.get_secret_value():
            raise ConnectionCheckError(
                "Telegram API Worker вернул HTTP 404. Проверьте URL и токен Worker.", can_try_proxy=True
            ) from None
        raise ConnectionCheckError("Telegram вернул 404. Проверьте токен от BotFather.") from None
    except ClientDecodeError as exc:
        # A Worker or another HTTPS intermediary may return plain text/HTML
        # instead of Telegram JSON. aiogram then raises ClientDecodeError (not
        # TelegramForbiddenError), even for a normal plain-text HTTP 403.
        # Do not log the body or underlying decoder exception; either can echo secrets.
        body = exc.data
        if isinstance(body, bytes):
            body = body[:120].decode("utf-8", errors="replace")
        forbidden = isinstance(body, str) and body.strip().casefold() in {"forbidden", "403 forbidden"}
        if settings.telegram_api_url.get_secret_value():
            reason = (
                "Telegram API Worker ответил текстом Forbidden. Проверьте BOT_TOKEN Worker: "
                "он должен совпадать с токеном именно этого бота. "
                if forbidden else "Telegram API Worker вернул некорректный ответ вместо Telegram JSON. "
            )
            raise ConnectionCheckError(
                reason + "Введите другой URL или api=- для официального Telegram API.", can_try_proxy=True
            ) from None
        if forbidden:
            raise ConnectionCheckError(
                "Соединение с Telegram вернуло Forbidden вместо Telegram JSON. Проверьте маршрут и прокси.",
                can_try_proxy=True,
            ) from None
        raise ConnectionCheckError("Telegram вернул некорректный ответ; проверьте доступность API.") from None
    except TelegramRetryAfter as exc:
        raise ConnectionCheckError(
            f"Telegram ограничил запросы. Повторите через {exc.retry_after} секунд."
        ) from None
    except (TelegramNetworkError, TimeoutError, ConnectionError) as exc:
        detail = safe_error(settings, exc)
        certificate_error = any(
            marker in detail.lower()
            for marker in (
                "certificate_verify_failed",
                "certificate verify failed",
                "sslcertverificationerror",
            )
        )
        if certificate_error:
            raise ConnectionCheckError(
                "Ошибка проверки сертификата Telegram. Проверьте дату на VPS и ca-certificates. "
                f"Причина: {detail}"
            ) from None
        raise ConnectionCheckError(
            f"Нет соединения с Telegram. Причина: {detail}", can_try_proxy=True
        ) from None
    except Exception as exc:
        raise ConnectionCheckError(f"Ошибка клиента Telegram. Причина: {safe_error(settings, exc)}") from None
    finally:
        if bot is not None:
            await bot.session.close()


def playerok_error(exc):
    # The pinned SDK exposes these exception names and error_code/status_code fields.
    name = type(exc).__name__
    code = str(getattr(exc, "error_code", "")).upper()
    status = getattr(exc, "status_code", None)
    if isinstance(exc, PlayerokAssetsError):
        return ConnectionCheckError(str(exc))
    if isinstance(exc, FileNotFoundError):
        return ConnectionCheckError(
            "PlayerokAPI не нашёл локальный файл. Требуется исправление установки библиотеки."
        )
    if isinstance(exc, PermissionError):
        return ConnectionCheckError(
            "PlayerokAPI не может прочитать или записать локальный файл. Проверьте права сервиса."
        )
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
        if isinstance(exc, (FileNotFoundError, PermissionError)):
            message = playerok_error(exc)
            raise ConnectionCheckError(f"{message} Причина: {safe_error(settings, exc)}") from None
        raise playerok_error(exc) from None


async def check_holdboost(settings):
    client = HoldboostClient(
        settings.model_copy(update={"request_timeout": min(settings.request_timeout, 15)})
    )
    try:
        await client.check_connection()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {401, 403}:
            raise ConnectionCheckError(
                "HoldBoost отклонил API-ключ. Проверьте ключ и разрешение на чтение."
            ) from None
        raise ConnectionCheckError(
            f"HoldBoost временно недоступен (HTTP {exc.response.status_code})."
        ) from None
    except HoldboostResponseError as exc:
        raise ConnectionCheckError(str(exc)) from None
    except httpx.RequestError:
        raise ConnectionCheckError(
            "Нет соединения с HoldBoost. Проверьте сеть или настройте VLESS.", can_try_proxy=True
        ) from None
    except ValueError:
        raise ConnectionCheckError(
            "Не удалось прочитать заказы HoldBoost. Проверьте ключ и адрес API."
        ) from None
    finally:
        await client.close()
