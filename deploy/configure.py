"""Interactive installer configuration; never interpret .env as shell code."""

import argparse
import asyncio
import getpass
import sys
from pathlib import Path
from urllib.parse import urlsplit

from aiogram.utils.token import TokenValidationError, validate_token
from dotenv import dotenv_values, set_key
from pydantic import ValidationError

from salesbot.config import Settings
from salesbot.healthcheck import ConnectionCheckError, check_holdboost, check_playerok, check_telegram
from salesbot.vpn import parse_vless, setup_vpn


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
    except (OSError, EOFError) as exc:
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
    playerok_token = values.get("PLAYEROK_TOKEN") or ""
    cookies = values.get("PLAYEROK_COOKIES") or ""
    credentials_missing = not playerok_token and not has_auth_cookies(cookies)
    while True:
        # Always offer browser cookies during initial setup, even with a token.
        if not cookies and (template or credentials_missing):
            cookies = prompt(
                "Откройте Playerok → Cookie-Editor → Export → HeaderString.\n"
                "Вставьте HeaderString целиком (ввод скрыт; Enter — использовать отдельный токен): ",
                True,
            )
        try:
            cookies = cookie_header(cookies)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            cookies = ""
            # A bad pasted header must be entered again, even on a resumed installation.
            template = True
            continue
        if has_auth_cookies(cookies):
            break
        if not playerok_token:
            playerok_token = prompt(
                "Токен сессии Playerok (альтернатива HeaderString; Enter — повторить импорт cookies): ", True
            )
            if playerok_token:
                changes["PLAYEROK_TOKEN"] = playerok_token
        if playerok_token:
            break
        print(
            "HeaderString должен содержать cookie token, access или refresh, либо укажите отдельный токен.",
            file=sys.stderr,
        )
        cookies = ""
    if cookies:
        # Account(cookies=...) ignores a separately supplied token when the header is nonempty.
        if playerok_token and not has_auth_cookies(cookies):
            cookies = f"token={playerok_token}; {cookies}"
        if cookies != values.get("PLAYEROK_COOKIES"):
            changes["PLAYEROK_COOKIES"] = cookies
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
            ("PLAYEROK_USER_AGENT", "User-Agent браузера Playerok (Enter — стандартный): "),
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


def verify_connections(path: Path, prompt=terminal_prompt, checks=None, vpn_setup=None):
    vpn_setup = vpn_setup or setup_vpn
    configured_vless = dotenv_values(path).get("BOT_VLESS_URL")
    if configured_vless:
        vpn_setup(path, configured_vless)
    checks = checks or (
        ("Telegram", check_telegram),
        ("Playerok", check_playerok),
        ("HoldBoost", check_holdboost),
    )
    for source, check in checks:
        while True:
            settings = Settings(_env_file=path)
            print(f"[buh] Проверяю подключение: {source}…", flush=True)
            try:
                updates = asyncio.run(check(settings)) or {}
            except ConnectionCheckError as exc:
                print(f"[buh] {source}: {exc}", file=sys.stderr, flush=True)
                if not exc.can_try_proxy:
                    raise RuntimeError(
                        f"Проверка {source} не пройдена. Исправьте .env и повторите установку."
                    ) from None
                proxy_field = {"Telegram": "TELEGRAM_PROXY", "Playerok": "PLAYEROK_PROXY"}.get(source)
                if not proxy_field:
                    raise RuntimeError(f"Для {source} не настроен ввод прокси.") from None
                print(
                    "Прокси может помочь при сетевой блокировке."
                    + (" Также проверьте актуальность cookies." if source == "Playerok" else ""),
                    flush=True,
                )
                while True:
                    raw = prompt(
                        f"HTTP-прокси для {source} (ввод скрыт): http://login:password@IP:PORT; "
                        "либо VLESS Reality-ссылка для всех API бота. "
                        "«-» — попробовать без прокси; Enter — прервать установку: ",
                        True,
                    )
                    if not raw:
                        raise RuntimeError(
                            f"Проверка {source} не завершена. Настройки сохранены; сервис не запускается."
                        )
                    try:
                        if raw.replace("\\:", ":").startswith("vless://"):
                            parse_vless(raw)
                            vpn_setup(path, raw)
                            # Recheck every API after switching the bot's transport.
                            return verify_connections(
                                path, prompt=prompt, checks=checks, vpn_setup=lambda *_: None
                            )
                        if settings.bot_vless_url.get_secret_value():
                            raise ValueError(
                                "Для бота включён VLESS. Введите новую VLESS-ссылку; "
                                "для явного отключения удалите BOT_VLESS_URL из .env."
                            )
                        proxy = "" if raw == "-" else proxy_url(raw)
                    except ValueError as error:
                        print(str(error), file=sys.stderr)
                        continue
                    set_key(path, proxy_field, proxy, quote_mode="always")
                    break
            else:
                # Playerok may refresh/rotate session cookies during the probe.
                if updates.get("PLAYEROK_COOKIES"):
                    set_key(path, "PLAYEROK_COOKIES", updates["PLAYEROK_COOKIES"], quote_mode="always")
                print(f"[buh] {source}: подключение успешно.", flush=True)
                break


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("env_file", type=Path)
    parser.add_argument("--new", action="store_true")
    args = parser.parse_args()
    try:
        configure(args.env_file, fresh=args.new)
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
