"""Transactional, interactive VLESS settings for the dedicated reporting bot."""

import argparse
import asyncio
import getpass
import grp
import os
import stat
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path

from dotenv import dotenv_values, set_key

from salesbot.config import Settings
from salesbot.healthcheck import check_holdboost, check_playerok, check_telegram
from salesbot.vpn import INSTALL_ROOT, SYSTEMD_ROOT, VPN_SERVICE, parse_vless, setup_vpn, systemctl

BOT_SERVICE = "playerok-analytics.service"
LOCK_FILE = Path("/run/lock/buh-install.lock")


def service_state(service):
    result = subprocess.run(
        ["systemctl", "is-active", service], capture_output=True, text=True, timeout=15
    )
    state = result.stdout.strip()
    return state if state in {"active", "activating", "reloading", "deactivating", "inactive", "failed"} else "unknown"


def protected_path(path):
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise RuntimeError("Настройки VLESS не должны быть символическими ссылками.")
    if path.exists() and not path.is_file():
        raise RuntimeError("Неверный тип файла настроек VLESS.")
    return path


def snapshot(path):
    protected_path(path)
    if not path.exists():
        return None
    info = path.stat()
    return path.read_bytes(), stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid


def restore_file(path, saved):
    protected_path(path)
    if saved is None:
        path.unlink(missing_ok=True)
        return
    content, mode, uid, gid = saved
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".vless-restore-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            os.fchmod(stream.fileno(), mode)
            os.fchown(stream.fileno(), uid, gid)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def secure_env(path):
    path.chmod(0o640)
    os.chown(path, 0, grp.getgrnam("salesbot").gr_gid)


def read_link():
    # The URI must never appear in the terminal, subprocess command line or shell history.
    with open("/dev/tty", "w", encoding="utf-8") as terminal:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass("Вставьте VLESS Reality ссылку (ввод скрыт): ", stream=terminal).strip()


async def verify(path, checks=None):
    if checks is None:
        # Keep Playerok last: its read-only login can rotate cookies.
        checks = (("Telegram", check_telegram), ("HoldBoost", check_holdboost), ("Playerok", check_playerok))
    settings = Settings(_env_file=path)
    for name, check in checks:
        print(f"[buh] Проверяю {name}…", flush=True)
        try:
            updates = await check(settings) or {}
        except Exception:
            # Even third-party SDK errors must never expose URI or other credentials.
            raise RuntimeError(f"Проверка {name} не пройдена. Проверьте подключение и авторизацию.") from None
        if updates.get("PLAYEROK_COOKIES"):
            set_key(path, "PLAYEROK_COOKIES", updates["PLAYEROK_COOKIES"], quote_mode="always")
        print(f"[buh] {name}: подключение успешно.", flush=True)


def reconfigure(base, units, link):
    """Apply only after format validation; restore files and running services on failure."""
    env = base / ".env"
    config = base / "vpn/client.json"
    unit = units / VPN_SERVICE
    dependency = units / (BOT_SERVICE + ".d") / "buh-vpn.conf"

    if link is not None:
        parse_vless(link)
    if not protected_path(env).is_file():
        raise RuntimeError("Бот ещё не установлен: файл настроек отсутствует.")
    files = {path: snapshot(path) for path in (env, config, unit, dependency)}
    old_bot = service_state(BOT_SERVICE)
    old_vpn = service_state(VPN_SERVICE)
    was_running = old_bot in {"active", "activating", "reloading"}
    # A failed service may be repaired by this command too; an intentionally stopped
    # bot stays stopped. Its user can launch it with buh start.
    should_start = was_running or old_bot == "failed"
    try:
        if was_running:
            systemctl("stop", BOT_SERVICE)
        if old_vpn in {"active", "activating", "reloading"} or service_state(VPN_SERVICE) == "active":
            systemctl("stop", VPN_SERVICE)
        if link is not None:
            # A missing local proxy value is repaired by setup_vpn; previous malformed
            # proxy data is replaced while preserving all unrelated settings.
            try:
                from urllib.parse import urlsplit

                previous = urlsplit(dotenv_values(env).get("BOT_VPN_PROXY") or "")
                _ = previous.port
            except ValueError:
                set_key(env, "BOT_VPN_PROXY", "", quote_mode="always")
            setup_vpn(env, link)
        else:
            set_key(env, "BOT_VLESS_URL", "", quote_mode="always")
            set_key(env, "BOT_VPN_PROXY", "", quote_mode="always")
            dependency.unlink(missing_ok=True)
            systemctl("daemon-reload")
        secure_env(env)
        asyncio.run(verify(env))
        secure_env(env)
        if link is None:
            config.unlink(missing_ok=True)
        if should_start:
            systemctl("start", BOT_SERVICE)
            time.sleep(2)
            if service_state(BOT_SERVICE) != "active":
                raise RuntimeError("Бот не запустился с новыми настройками.")
        elif link is not None:
            systemctl("stop", VPN_SERVICE)
    except BaseException:
        print("[buh] Новые настройки не применены. Восстанавливаю предыдущие.", flush=True)
        try:
            if service_state(BOT_SERVICE) in {"active", "activating", "reloading"}:
                systemctl("stop", BOT_SERVICE)
            if service_state(VPN_SERVICE) in {"active", "activating", "reloading"}:
                systemctl("stop", VPN_SERVICE)
            for path, saved in files.items():
                restore_file(path, saved)
            secure_env(env)
            systemctl("daemon-reload")
            if old_vpn in {"active", "activating", "reloading"} and files[unit] is not None:
                systemctl("start", VPN_SERVICE)
            if was_running:
                systemctl("start", BOT_SERVICE)
        except BaseException:
            raise RuntimeError("Не удалось полностью восстановить сервис. Проверьте buh status.") from None
        raise
    print("[buh] VLESS настроен." if link is not None else "[buh] VLESS выключен.", flush=True)
    if not should_start:
        print("[buh] Бот оставлен остановленным. Запуск: sudo buh start", flush=True)


def status(base):
    path = protected_path(base / ".env")
    values = dotenv_values(path) if path.exists() else {}
    enabled = bool(values.get("BOT_VLESS_URL"))
    print("VLESS: " + ("настроен" if enabled else "выключен"))
    print("Локальный прокси: " + ("настроен" if enabled and values.get("BOT_VPN_PROXY") else "не настроен"))
    print("Сервис VLESS: " + service_state(VPN_SERVICE))
    print("Сервис бота: " + service_state(BOT_SERVICE))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Настройка VLESS Reality только для отчётного бота")
    parser.add_argument("action", choices=("set", "status", "off"), nargs="?", default="set")
    args = parser.parse_args(argv)
    if sys.platform != "linux" or os.geteuid() != 0:
        print("Запустите sudo buh vless на Linux VPS.", file=sys.stderr)
        return 1
    try:
        if args.action == "status":
            status(INSTALL_ROOT)
            return 0
        import fcntl

        with os.fdopen(os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.action == "set":
                link = read_link()
                if not link:
                    print("Отменено; настройки не менялись.")
                    return 0
            else:
                link = None
                values = dotenv_values(protected_path(INSTALL_ROOT / ".env"))
                if not values.get("BOT_VLESS_URL") and not values.get("BOT_VPN_PROXY"):
                    print("VLESS уже выключен.")
                    return 0
            reconfigure(INSTALL_ROOT, SYSTEMD_ROOT, link)
        return 0
    except BlockingIOError:
        print("Уже выполняется установка, настройка или обновление. Повторите позже.", file=sys.stderr)
    except (KeyboardInterrupt, EOFError):
        print("Настройка отменена.", file=sys.stderr)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, getpass.GetPassWarning):
        # Do not echo arbitrary errors: they can contain .env values.
        print("Не удалось изменить VLESS. Проверьте формат REALITY-ссылки, сеть и состояние buh status.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
