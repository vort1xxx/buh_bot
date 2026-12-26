"""Interactive installer configuration; never interpret .env as shell code."""

import argparse
import asyncio
import getpass
import subprocess
import sys
import warnings
from pathlib import Path
from urllib.parse import urlsplit

from aiogram.utils.token import TokenValidationError, validate_token
from dotenv import dotenv_values, set_key
from pydantic import SecretStr, ValidationError

from salesbot.config import Settings, normalize_playerok_api_key, normalize_telegram_api_url
from salesbot.healthcheck import ConnectionCheckError, check_holdboost, check_playerok, check_telegram
from salesbot.vpn import disable_vpn_for_setup, parse_vless, setup_vpn


def normalize_token(value):
    value = (value or "").strip().removeprefix("\ufeff")
    # Some SSH terminals preserve bracketed-paste markers in password input.
    value = value.removeprefix("\x1b[200~").removesuffix("\x1b[201~").strip()
    if value.startswith("TELEGRAM_BOT_TOKEN="):
        value = value.partition("=")[2].strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1].strip()
    return value


def token_error(value):
    if not value:
        return "Получен пустой ввод. Вставьте токен и нажмите Enter; символы при вводе скрыты."
    if "replace_with" in value:
        return "Введён пример из .env.example. Нужен настоящий токен от BotFather."
    if any(char.isspace() for char in value):
        return "Внутри токена есть пробел или перенос строки. Скопируйте только токен целиком."
    if any(ord(char) < 32 or char in "\x7f\ufeff\u200b" for char in value):
        return "В токен попали управляющие или невидимые символы. Скопируйте его заново."
    left, separator, right = value.partition(":")
    if not separator:
        return "В полученном вводе нет двоеточия «:». Формат токена Telegram: числовой_ID:секрет."
    if not left.isascii() or not left.isdigit():
        return "До двоеточия должен быть числовой ID бота. Вставьте токен от BotFather целиком."
    if not right:
        return "После двоеточия нет секретной части. Вставьте полный токен от BotFather."
    try:
        validate_token(value)
    except TokenValidationError:
        return "Формат токена не принят библиотекой Telegram. Скопируйте токен от BotFather заново."
    return None


def valid_token(value):
    return token_error(value) is None


def valid_admin(value):
    return bool(value and value.isascii() and value.isdigit() and int(value) > 0)


def cookie_header(value):
    value = value.strip().removeprefix("\ufeff")
    value = value.removeprefix("\x1b[200~").removesuffix("\x1b[201~").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1].strip()
    if value.lower().startswith("cookie:"):
        value = value.split(":", 1)[1].strip()
    error = "В Cookie-Editor выберите Export → HeaderString и вставьте строку имя=значение; имя=значение."
    if value.startswith(("[", "{", "#")) or any(char in value for char in "\r\n\t"):
        raise ValueError(error)
    if value:
        for part in value.split(";"):
            if not part.strip():
                continue
            key, separator, item = part.strip().partition("=")
            if not separator or not key:
                raise ValueError(error)
    return value


def has_auth_cookies(value):
    return any(
        part.strip().partition("=")[0] in {"token", "access", "refresh"} and part.strip().partition("=")[2]
        for part in value.split(";")
    )


def proxy_url(value):
    value = value.strip()
    if not value:
        return ""
    if "://" not in value:
        value = "http://" + value
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme == "http"
            and parsed.hostname
            and parsed.port
            and parsed.path in {"", "/"}
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Формат HTTP-прокси: http://login:password@IP:PORT или http://IP:PORT.")
    return value


def terminal_prompt(label, secret=False):
    # The installer itself may arrive over stdin (curl | sudo bash).
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        with (
            open("/dev/tty", encoding="utf-8") as terminal_input,
            open("/dev/tty", "w", encoding="utf-8", buffering=1) as terminal_output,
        ):
            if secret:
                with warnings.catch_warnings():
                    warnings.simplefilter("error", getpass.GetPassWarning)
                    value = getpass.getpass(label, stream=terminal_output)
            else:
                terminal_output.write(label)
                # Line buffering does not flush a prompt without a newline.
                terminal_output.flush()
                value = terminal_input.readline()
                if not value:
                    raise RuntimeError("Ввод прерван")
            # Keep the next prompt/error on its own line, even with terminal echo disabled.
            terminal_output.write("\n")
            terminal_output.flush()
            return value.strip()
    except (OSError, EOFError, getpass.GetPassWarning) as exc:
        raise RuntimeError("Нет терминала для ввода. Заполните .env и повторите установку.") from exc


def configure(path: Path, fresh=False, prompt=terminal_prompt):
    values = dotenv_values(path)
    # A just-created example has a syntactically valid but fake admin id.
    template = fresh or "replace_with" in (values.get("TELEGRAM_BOT_TOKEN") or "")
    admin = "" if template else values.get("ADMIN_ID", "")
    token = normalize_token(values.get("TELEGRAM_BOT_TOKEN", ""))
    changes = {}
    if valid_token(token) and token != values.get("TELEGRAM_BOT_TOKEN"):
        changes["TELEGRAM_BOT_TOKEN"] = token
    while not valid_token(token):
        token = normalize_token(prompt("Токен Telegram-бота (ввод скрыт): ", True))
        error = token_error(token)
        if error:
            print(error, file=sys.stderr, flush=True)
        else:
            changes["TELEGRAM_BOT_TOKEN"] = token
            print("Формат токена принят. Действительность проверится подключением к Telegram.", flush=True)
    while not valid_admin(admin):
        admin = prompt("Ваш числовой Telegram ADMIN_ID: ", False)
        if not valid_admin(admin):
            print("ADMIN_ID должен быть положительным целым числом.", file=sys.stderr)
        else:
            changes["ADMIN_ID"] = admin
    malformed_key = False
    try:
        playerok_key = normalize_playerok_api_key(values.get("PLAYEROK_API_KEY") or "")
    except ValueError:
        playerok_key = ""
        malformed_key = True
        print("Сохранён неверный формат API-ключа Playerok. Введите новый.", file=sys.stderr)
    old_auth = bool(values.get("PLAYEROK_TOKEN") or has_auth_cookies(values.get("PLAYEROK_COOKIES") or ""))
    # Existing cookie installations keep working until the operator explicitly
    # migrates with buh api-key. New and resumed empty installs require the key.
    if playerok_key:
        if playerok_key != values.get("PLAYEROK_API_KEY"):
            changes["PLAYEROK_API_KEY"] = playerok_key
    elif fresh or malformed_key or not old_auth:
        while not playerok_key:
            raw = prompt(
                "API-ключ Playerok (https://playerok.com/api-keys; ввод скрыт): ", True
            )
            try:
                playerok_key = normalize_playerok_api_key(raw)
                if not playerok_key:
                    raise ValueError
            except ValueError:
                print("Введите действительный API-ключ Playerok без пробелов.", file=sys.stderr)
                continue
        changes["PLAYEROK_API_KEY"] = playerok_key
    else:
        print("Сохранена прежняя авторизация. Для перехода на API-ключ: sudo buh api-key", flush=True)
    key = values.get("HOLDBOOST_API_KEY") or ""
    while not key:
        key = prompt(
            "API-ключи HoldBoost с правом чтения (один или несколько через запятую; ввод скрыт): ", True
        )
        if key:
            changes["HOLDBOOST_API_KEY"] = key
        else:
            print("Введите API-ключ HoldBoost.", file=sys.stderr)
    if fresh:
        for name, label in (
            ("REPORT_CHAT_ID", "ID чата для отчётов (Enter — отправлять администратору): "),
        ):
            if values.get(name):
                continue
            value = prompt(label, False)
            if value:
                changes[name] = value
    for key, value in changes.items():
        set_key(path, key, value, quote_mode="always")
    settings = Settings(_env_file=path)
    # Keep service writable paths consistent with the supplied hardened unit.
    base = path.parent.resolve()
    for configured, folder in ((settings.database_path, "data"), (settings.log_directory, "logs")):
        resolved = configured.resolve() if configured.is_absolute() else (base / configured).resolve()
        root = base / folder
        if not resolved.is_relative_to(root):
            raise RuntimeError(f"Путь для {folder} должен находиться внутри {root}; проверьте .env.")
    print("Настройки проверены; секреты сохранены в .env.", flush=True)
    return settings


def has_terminal():
    try:
        with open("/dev/tty", encoding="utf-8") as terminal:
            return terminal.isatty()
    except OSError:
        return False


def configure_network_options(path: Path, prompt=terminal_prompt):
    """Collect optional transports before the first live API request.

    Keep configured values on repeat installs; the actual VPN setup and API
    verification are handled immediately afterward by verify_connections.
    """
    values = dotenv_values(path)
    if not values.get("BOT_VLESS_URL"):
        while True:
            raw = prompt("VLESS Reality для всех API (ввод скрыт; Enter — без VLESS): ", True)
            if not raw:
                break
            try:
                parse_vless(raw)
            except ValueError as exc:
                print(str(exc), file=sys.stderr, flush=True)
                continue
            set_key(path, "BOT_VLESS_URL", raw, quote_mode="always")
            break
    if not values.get("TELEGRAM_API_URL"):
        while True:
            raw = prompt(
                "URL своего Telegram API Worker (HTTPS; Enter — официальный Telegram API): ", False
            )
            if not raw:
                break
            try:
                base = normalize_telegram_api_url(raw)
            except ValueError as exc:
                print(str(exc), file=sys.stderr, flush=True)
                continue
            set_key(path, "TELEGRAM_API_URL", base, quote_mode="always")
            break


def prepare_vpn_with_retry(path, link, prompt, vpn_setup, vpn_off):
    """An interrupted or invalid VPN setup must not require editing .env manually."""
    while True:
        if link == "vless=-":
            vpn_off(path)
            return
        try:
            parse_vless(link)
            vpn_setup(path, link)
            return
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
            # Never include the raw exception or pasted URI; it may contain a secret.
            print("[buh] Не удалось подготовить VLESS. Проверьте ссылку и доступность Xray.",
                  file=sys.stderr, flush=True)
        link = prompt("Новая VLESS-ссылка (ввод скрыт), vless=- — без VLESS; Enter — прервать установку: ", True)
        if not link:
            raise RuntimeError("VLESS не настроен. Установка остановлена; данные сохранены.")


def verify_connections(path: Path, prompt=terminal_prompt, checks=None, vpn_setup=None, *, vpn_off=None, _prepared=False):
    vpn_setup = vpn_setup or setup_vpn
    vpn_off = vpn_off or disable_vpn_for_setup
    configured_vless = dotenv_values(path).get("BOT_VLESS_URL")
    if configured_vless and not _prepared:
        prepare_vpn_with_retry(path, configured_vless, prompt, vpn_setup, vpn_off)
    checks = checks or (
        ("Telegram", check_telegram),
        ("Playerok", check_playerok),
        ("HoldBoost", check_holdboost),
    )
    for source, check in checks:
        pending_playerok_key = None
        while True:
            settings = Settings(_env_file=path)
            if pending_playerok_key is not None:
                settings = settings.model_copy(update={"playerok_api_key": SecretStr(pending_playerok_key)})
            print(f"[buh] Проверяю подключение: {source}…", flush=True)
            try:
                updates = asyncio.run(check(settings)) or {}
            except ConnectionCheckError as exc:
                print(f"[buh] {source}: {exc}", file=sys.stderr, flush=True)
                if source == "Playerok" and exc.can_replace_playerok_key:
                    while True:
                        raw = prompt(
                            "Новый API-ключ Playerok (https://playerok.com/api-keys; "
                            "ввод скрыт; Enter — прервать установку): ", True
                        )
                        if not raw:
                            raise RuntimeError(
                                "API-ключ Playerok не принят. Предыдущие настройки сохранены."
                            ) from None
                        try:
                            pending_playerok_key = normalize_playerok_api_key(raw)
                            if not pending_playerok_key:
                                raise ValueError
                        except ValueError:
                            print("Введите API-ключ Playerok, а не cookie или токен браузера.", file=sys.stderr)
                            continue
                        break
                    continue
                if not exc.can_try_proxy:
                    raise RuntimeError(
                        f"Проверка {source} не пройдена. Исправьте .env и повторите установку."
                    ) from None
                proxy_field = {"Telegram": "TELEGRAM_PROXY", "Playerok": "PLAYEROK_PROXY"}.get(source)
                print(
                    "Прокси может помочь при сетевой блокировке."
                    + (" Также проверьте срок действия API-ключа." if source == "Playerok" else ""),
                    flush=True,
                )
                while True:
                    alternatives = (
                        f"HTTP-прокси для {source}: http://login:password@IP:PORT; " if proxy_field else ""
                    )
                    if source == "Telegram":
                        alternatives += "HTTPS URL своего Worker или api=- для официального Telegram API; "
                    raw = prompt(
                        alternatives + "VLESS Reality-ссылка для всех API бота, vless=- — отключить VLESS. "
                        "«-» — попробовать без HTTP-прокси; Enter — прервать установку (ввод скрыт): ", True
                    )
                    if not raw:
                        raise RuntimeError(
                            f"Проверка {source} не завершена. Настройки сохранены; сервис не запускается."
                        )
                    try:
                        if raw.replace("\\:", ":").startswith("vless://") or raw == "vless=-":
                            prepare_vpn_with_retry(path, raw, prompt, vpn_setup, vpn_off)
                            # Recheck every API after each switch; retain the real
                            # setup function for a later retry with a different link.
                            return verify_connections(
                                path, prompt=prompt, checks=checks, vpn_setup=vpn_setup,
                                vpn_off=vpn_off, _prepared=True
                            )
                        if source == "Telegram" and (raw.startswith("https://") or raw == "api=-"):
                            custom = "" if raw == "api=-" else normalize_telegram_api_url(raw)
                            set_key(path, "TELEGRAM_API_URL", custom, quote_mode="always")
                            break
                        if not proxy_field:
                            raise ValueError("Для HoldBoost используйте VLESS Reality-ссылку.")
                        if settings.bot_vless_url.get_secret_value():
                            raise ValueError(
                                "Для бота включён VLESS. Введите новую VLESS-ссылку; "
                                "для явного отключения введите vless=-."
                            )
                        proxy = "" if raw == "-" else proxy_url(raw)
                    except ValueError as error:
                        print(str(error), file=sys.stderr)
                        continue
                    set_key(path, proxy_field, proxy, quote_mode="always")
                    break
            else:
                # Commit a replacement key only after read-only verification.
                if pending_playerok_key is not None:
                    set_key(path, "PLAYEROK_API_KEY", pending_playerok_key, quote_mode="always")
                # Only old installations can receive rotated browser cookies.
                if not settings.playerok_api_key.get_secret_value() and updates.get("PLAYEROK_COOKIES"):
                    set_key(path, "PLAYEROK_COOKIES", updates["PLAYEROK_COOKIES"], quote_mode="always")
                print(f"[buh] {source}: подключение успешно.", flush=True)
                break


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("env_file", type=Path)
    parser.add_argument("--new", action="store_true")
    parser.add_argument("--network-setup", action="store_true")
    args = parser.parse_args()
    try:
        configure(args.env_file, fresh=args.new)
        if (args.new or args.network_setup) and has_terminal():
            configure_network_options(args.env_file)
        verify_connections(args.env_file)
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, item["loc"])) for item in exc.errors(include_input=False))
        print(f"Ошибка настроек .env в полях: {fields}", file=sys.stderr)
        raise SystemExit(1) from None
    except (RuntimeError, KeyboardInterrupt) as exc:
        print(f"Настройка не завершена: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
