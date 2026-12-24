"""Bot-only VLESS client. Never edits an existing Xray installation or system routes."""

import base64
import hashlib
import io
import json
import os
import platform
import re
import secrets
import socket
import subprocess
import time
import uuid
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import urlopen

from dotenv import dotenv_values, set_key

XRAY_VERSION = "v26.11.9"
ASSETS = {
    "x86_64": ("Xray-linux-64.zip", "b651f7e1d9966ee2c1b1ee1bf8b52c72771824d3065dce96bbc8bcc19ed95f82"),
    "aarch64": (
        "Xray-linux-arm64-v8a.zip",
        "64ed6858982a7f5eb85d88b811089063bd4f17561f4c8f44e0f1dc8e6f6430be",
    ),
}
VPN_SERVICE = "buh-vpn.service"
INSTALL_ROOT = Path("/opt/playerok-analytics")
SYSTEMD_ROOT = Path("/etc/systemd/system")


def parse_vless(value):
    # Accept a link copied with Markdown escaping, without changing its credentials.
    value = re.sub(r"\\([:./_?=&@#-])", r"\1", value.strip())
    try:
        uri = urlsplit(value)
        if uri.scheme != "vless" or not uri.hostname or uri.password or uri.path not in {"", "/"}:
            raise ValueError
        user_id = str(uuid.UUID(unquote(uri.username or "")))
        port = uri.port or 443
        query = parse_qs(uri.query, keep_blank_values=True)
        if any(len(items) != 1 for items in query.values()):
            raise ValueError
        args = {key: items[0] for key, items in query.items()}
        if args.get("type", "tcp") not in {"tcp", "raw"} or args.get("encryption", "none") != "none":
            raise ValueError
        if args.get("security") != "reality":
            raise ValueError
        public_key = args.get("pbk", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", public_key):
            raise ValueError
        if len(base64.urlsafe_b64decode(public_key + "=")) != 32:
            raise ValueError
        sid = args.get("sid", "")
        if not re.fullmatch(r"(?:[0-9a-fA-F]{2}){0,8}", sid):
            raise ValueError
        sni = args.get("sni", "")
        if not sni or any(char.isspace() or char in "/\\" for char in sni):
            raise ValueError
        fingerprint = args.get("fp", "chrome")
        if fingerprint not in {
            "chrome",
            "firefox",
            "safari",
            "ios",
            "android",
            "edge",
            "random",
            "randomized",
        }:
            raise ValueError
        flow = args.get("flow", "")
        if flow not in {"", "xtls-rprx-vision"}:
            raise ValueError
        return {
            "address": uri.hostname,
            "port": port,
            "id": user_id,
            "flow": flow,
            "serverName": sni,
            "fingerprint": fingerprint,
            "publicKey": public_key,
            "shortId": sid,
            "spiderX": args.get("spx", "/"),
        }
    except (ValueError, TypeError):
        raise ValueError(
            "Нужна VLESS Reality-ссылка с UUID, type=tcp, sni, pbk и sid. Ссылка в ошибке не выводится."
        ) from None


def xray_config(link, port, password):
    if not 1024 <= port <= 65535 or not password:
        raise ValueError("Для локального VPN нужен порт 1024–65535 и пароль прокси.")
    node = parse_vless(link)
    user = {"id": node["id"], "encryption": "none"}
    if node["flow"]:
        user["flow"] = node["flow"]
    return {
        "log": {"loglevel": "none"},
        "inbounds": [
            {
                "tag": "buh-local",
                "listen": "127.0.0.1",
                "port": port,
                "protocol": "http",
                "settings": {"accounts": [{"user": "buh", "pass": password}]},
            }
        ],
        "outbounds": [
            {
                "tag": "buh-vless",
                "protocol": "vless",
                "settings": {"vnext": [{"address": node["address"], "port": node["port"], "users": [user]}]},
                "streamSettings": {
                    "network": "tcp",
                    "security": "reality",
                    "realitySettings": {
                        name: node[name]
                        for name in ("serverName", "fingerprint", "publicKey", "shortId", "spiderX")
                    },
                },
            }
        ],
    }


def install_xray(base):
    name, expected = ASSETS.get(platform.machine(), (None, None))
    if not name:
        raise RuntimeError("Отдельный Xray для бота поддерживает Linux x86_64 и aarch64.")
    directory = base / "bin"
    directory.mkdir(mode=0o755, exist_ok=True)
    binary, stamp = directory / "buh-xray", directory / "buh-xray.version"
    if binary.is_file() and stamp.is_file() and stamp.read_text().strip() == XRAY_VERSION:
        return binary
    print("[buh] Загружаю отдельный Xray для бота (существующий Xray не меняется)…", flush=True)
    try:
        with urlopen(
            f"https://github.com/XTLS/Xray-core/releases/download/{XRAY_VERSION}/{name}", timeout=45
        ) as response:
            archive = response.read(100_000_001)
        if len(archive) > 100_000_000 or hashlib.sha256(archive).hexdigest() != expected:
            raise RuntimeError("Контрольная сумма Xray не совпала; установка прекращена.")
        with zipfile.ZipFile(io.BytesIO(archive)) as package:
            content = package.read("xray")
        temporary = directory / "buh-xray.new"
        temporary.write_bytes(content)
        temporary.chmod(0o755)
        temporary.replace(binary)
        stamp.write_text(XRAY_VERSION + "\n")
    except RuntimeError:
        raise
    except Exception:
        raise RuntimeError("Не удалось загрузить отдельный Xray из официального GitHub-релиза.") from None
    return binary


def systemctl(*args):
    result = subprocess.run(["systemctl", *args], capture_output=True, timeout=45)
    if result.returncode:
        raise RuntimeError(
            "Не удалось выполнить действие с buh-vpn.service. Проверьте systemctl status buh-vpn.service."
        )


def setup_vpn(env_file, link):
    """Called by the root installer, with the URI received through hidden terminal input."""
    parse_vless(link)
    if platform.system() != "Linux" or os.geteuid() != 0:
        raise RuntimeError("Настройка buh-vpn.service выполняется установщиком от root на Linux VPS.")
    import grp

    base = env_file.parent.resolve()
    if base != INSTALL_ROOT:
        raise RuntimeError("Автоматический VPN ожидает установку в /opt/playerok-analytics.")
    values = dotenv_values(env_file)
    try:
        port = int(values.get("BOT_VPN_PORT") or "18089")
    except ValueError:
        raise RuntimeError("BOT_VPN_PORT должен быть числом.") from None
    if not 1024 <= port <= 65535:
        raise RuntimeError("BOT_VPN_PORT должен быть между 1024 и 65535.")
    try:
        previous = urlsplit(values.get("BOT_VPN_PROXY") or "")
        previous_port = previous.port
    except ValueError:
        # Recover an interrupted setup with a stale/generated proxy value.
        previous = urlsplit("")
        previous_port = None
    active = (
        subprocess.run(["systemctl", "is-active", "--quiet", VPN_SERVICE], capture_output=True).returncode
        == 0
    )
    if active and (previous.hostname != "127.0.0.1" or previous_port != port):
        # The dedicated service can still own the old port when the .env write
        # was interrupted. Stop only that service; never touch a shared Xray.
        systemctl("stop", VPN_SERVICE)
        active = False
    if not active:
        try:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", port))
        except OSError:
            raise RuntimeError(
                "Локальный порт занят. Измените BOT_VPN_PORT; действующий Xray-узел не затрагивается."
            ) from None
    password = previous.password if previous.hostname == "127.0.0.1" and previous.username == "buh" else None
    password = password or secrets.token_urlsafe(32)
    config = xray_config(link, port, password)
    folder = base / "vpn"
    if folder.is_symlink() or (base / "bin").is_symlink():
        raise RuntimeError("Каталоги vpn и bin не должны быть символическими ссылками.")
    folder.mkdir(mode=0o750, exist_ok=True)
    group_id = grp.getgrnam("salesbot").gr_gid
    os.chown(folder, 0, group_id)
    folder.chmod(0o750)
    config_file = folder / "client.json"
    if config_file.is_symlink():
        raise RuntimeError("Конфиг VPN не должен быть символической ссылкой.")
    descriptor = os.open(config_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        json.dump(config, output, ensure_ascii=False, indent=2)
    os.chown(config_file, 0, group_id)
    config_file.chmod(0o640)
    binary = install_xray(base)
    checked = subprocess.run(
        [str(binary), "run", "-test", "-config", str(config_file)], capture_output=True, timeout=20
    )
    if checked.returncode:
        raise RuntimeError(
            "Xray не принял конфиг VLESS. Проверьте параметры ссылки; значения в лог не выводятся."
        )
    unit = SYSTEMD_ROOT / "buh-vpn.service"
    unit.write_text((base / "deploy/buh-vpn.service").read_text(), encoding="utf-8")
    unit.chmod(0o644)
    dropin = SYSTEMD_ROOT / "playerok-analytics.service.d"
    dropin.mkdir(exist_ok=True)
    dependency = dropin / "buh-vpn.conf"
    dependency.write_text("[Unit]\nRequires=buh-vpn.service\nAfter=buh-vpn.service\n", encoding="utf-8")
    dependency.chmod(0o644)
    systemctl("daemon-reload")
    systemctl("restart", VPN_SERVICE)
    for _ in range(20):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.5)
    else:
        raise RuntimeError("Локальный прокси не запустился. Проверьте systemctl status buh-vpn.service.")
    systemctl("is-active", "--quiet", VPN_SERVICE)
    set_key(env_file, "BOT_VLESS_URL", re.sub(r"\\([:./_?=&@#-])", r"\1", link.strip()), quote_mode="always")
    set_key(env_file, "BOT_VPN_PROXY", f"http://buh:{password}@127.0.0.1:{port}", quote_mode="always")
    print(
        "[buh] VLESS готов: закрытый локальный прокси только для бота. Системные маршруты не менялись.",
        flush=True,
    )


def disable_vpn_for_setup(env_file):
    """Explicit installer choice only: stop the dedicated tunnel and retain other settings."""
    if platform.system() != "Linux" or os.geteuid() != 0 or env_file.parent.resolve() != INSTALL_ROOT:
        raise RuntimeError("Отключение VLESS выполняется установщиком от root на Linux VPS.")
    dependency = SYSTEMD_ROOT / "playerok-analytics.service.d/buh-vpn.conf"
    if dependency.is_symlink() or dependency.parent.is_symlink() or env_file.is_symlink():
        raise RuntimeError("Настройки VLESS не должны быть символическими ссылками.")
    active = subprocess.run(["systemctl", "is-active", "--quiet", VPN_SERVICE], capture_output=True)
    if active.returncode == 0:
        systemctl("stop", VPN_SERVICE)
    dependency.unlink(missing_ok=True)
    systemctl("daemon-reload")
    set_key(env_file, "BOT_VLESS_URL", "", quote_mode="always")
    set_key(env_file, "BOT_VPN_PROXY", "", quote_mode="always")
    print("[buh] VLESS отключён; остальные параметры сохранены.", flush=True)
