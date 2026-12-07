"""Interactive installer configuration; never interpret .env as shell code."""

import argparse
import getpass
import sys
from pathlib import Path

from aiogram.utils.token import TokenValidationError, validate_token
from dotenv import dotenv_values, set_key
from pydantic import ValidationError

from salesbot.config import Settings


def valid_token(value):
    if not value or "replace_with" in value:
        return False
    try:
        validate_token(value)
    except TokenValidationError:
        return False
    return True


def valid_admin(value):
    return bool(value and value.isascii() and value.isdigit() and int(value) > 0)


def terminal_prompt(label, secret=False):
    # The installer itself may arrive over stdin (curl | sudo bash).
    try:
        with (
            open("/dev/tty", encoding="utf-8") as terminal_input,
            open("/dev/tty", "w", encoding="utf-8", buffering=1) as terminal_output,
        ):
            if secret:
                return getpass.getpass(label, stream=terminal_output).strip()
            terminal_output.write(label)
            value = terminal_input.readline()
            if not value:
                raise RuntimeError("Ввод прерван")
            return value.strip()
    except (OSError, EOFError) as exc:
        raise RuntimeError("Нет терминала для ввода. Заполните .env и повторите установку.") from exc


def configure(path: Path, fresh=False, prompt=terminal_prompt):
    values = dotenv_values(path)
    # A just-created example has a syntactically valid but fake admin id.
    admin = "" if fresh else values.get("ADMIN_ID", "")
    token = values.get("TELEGRAM_BOT_TOKEN", "")
    changes = {}
    while not valid_token(token):
        token = prompt("Токен Telegram-бота (ввод скрыт): ", True)
        if not valid_token(token):
            print("Нужен токен от BotFather в формате ID:секрет.", file=sys.stderr)
        else:
            changes["TELEGRAM_BOT_TOKEN"] = token
    while not valid_admin(admin):
        admin = prompt("Ваш числовой Telegram ADMIN_ID: ", False)
        if not valid_admin(admin):
            print("ADMIN_ID должен быть положительным целым числом.", file=sys.stderr)
        else:
            changes["ADMIN_ID"] = admin
    if fresh:
        for key, label in (
            ("PLAYEROK_COOKIES", "Cookie Playerok (ввод скрыт, Enter — ручной ввод статистики): "),
            ("HOLDBOOST_API_KEY", "API-ключ HoldBoost (ввод скрыт, Enter — ручной ввод статистики): "),
        ):
            if values.get(key) or (key == "PLAYEROK_COOKIES" and values.get("PLAYEROK_TOKEN")):
                continue
            value = prompt(label, True)
            if value:
                changes[key] = value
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
    print("Настройки проверены; секреты сохранены в .env.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("env_file", type=Path)
    parser.add_argument("--new", action="store_true")
    args = parser.parse_args()
    try:
        configure(args.env_file, fresh=args.new)
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, item["loc"])) for item in exc.errors(include_input=False))
        print(f"Ошибка настроек .env в полях: {fields}", file=sys.stderr)
        raise SystemExit(1) from None
    except (RuntimeError, KeyboardInterrupt) as exc:
        print(f"Настройка не завершена: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
