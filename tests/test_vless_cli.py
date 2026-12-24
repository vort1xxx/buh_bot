import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from dotenv import dotenv_values, set_key

from salesbot import vless_cli as cli
from tests.test_vpn import LINK, LOCAL


@pytest.fixture
def setup(tmp_path, monkeypatch):
    base = tmp_path / "bot"
    units = tmp_path / "units"
    base.mkdir()
    units.mkdir()
    env = base / ".env"
    env.write_text(
        "TELEGRAM_BOT_TOKEN=123456789:TEST_ONLY_TOKEN\nADMIN_ID=100\n"
        "HOLDBOOST_API_KEY=secret-key\nPLAYEROK_TOKEN=test\n"
        "TELEGRAM_PROXY=http://192.0.2.20:8080\nPLAYEROK_PROXY=http://192.0.2.30:8080\n"
        "BOT_VLESS_URL=''\nBOT_VPN_PROXY=''\n",
        encoding="utf-8",
    )
    env.chmod(0o640)
    monkeypatch.setattr(cli, "secure_env", lambda path: path.chmod(0o640))

    states = {cli.BOT_SERVICE: "active", cli.VPN_SERVICE: "inactive"}
    calls = []

    def systemctl(action, service=None):
        calls.append((action, service))
        if action in {"start", "stop"}:
            states[service] = "active" if action == "start" else "inactive"

    monkeypatch.setattr(cli, "service_state", lambda service: states[service])
    monkeypatch.setattr(cli, "systemctl", systemctl)
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)

    config = base / "vpn/client.json"
    unit = units / cli.VPN_SERVICE
    dependency = units / (cli.BOT_SERVICE + ".d") / "buh-vpn.conf"

    def prepare(path, link):
        set_key(path, "BOT_VLESS_URL", link)
        set_key(path, "BOT_VPN_PROXY", LOCAL)
        for file in (config, unit, dependency):
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("new settings")
        states[cli.VPN_SERVICE] = "active"

    monkeypatch.setattr(cli, "setup_vpn", prepare)
    monkeypatch.setattr(cli, "verify", AsyncMock())
    return base, units, env, config, unit, dependency, states, calls


def test_replace_missing_proxy_and_preserve_unrelated_settings(setup, capsys):
    base, units, env, config, unit, dependency, states, calls = setup
    set_key(env, "BOT_VLESS_URL", LINK)
    before = dotenv_values(env)
    replacement = LINK.replace("#label", "#new")
    cli.reconfigure(base, units, replacement)
    after = dotenv_values(env)
    assert after == {**before, "BOT_VLESS_URL": replacement, "BOT_VPN_PROXY": LOCAL}
    assert config.exists() and unit.exists() and dependency.exists()
    assert states[cli.BOT_SERVICE] == "active"
    assert calls == [("stop", cli.BOT_SERVICE), ("start", cli.BOT_SERVICE)]
    assert cli.verify.await_count == 1
    assert LINK not in capsys.readouterr().out
    assert env.stat().st_mode & 0o777 == 0o640


def test_failed_new_connection_restores_running_bot_and_exact_settings(setup, capsys):
    base, units, env, config, unit, dependency, states, calls = setup
    cli.reconfigure(base, units, LINK)
    originals = {p: p.read_bytes() for p in (env, config, unit, dependency)}
    cli.verify.side_effect = RuntimeError("mock failed")
    with pytest.raises(RuntimeError, match="mock failed"):
        cli.reconfigure(base, units, LINK.replace("#label", "#different"))
    assert originals == {p: p.read_bytes() for p in originals}
    assert states[cli.VPN_SERVICE] == states[cli.BOT_SERVICE] == "active"
    assert "Восстанавливаю предыдущие" in capsys.readouterr().out


def test_failed_initial_setup_removes_only_created_vless_files(setup):
    base, units, env, config, unit, dependency, states, calls = setup
    before = env.read_bytes()
    existing = units / "xray.service"
    existing.write_text("unrelated")
    cli.verify.side_effect = RuntimeError("mock failed")
    with pytest.raises(RuntimeError):
        cli.reconfigure(base, units, LINK)
    assert env.read_bytes() == before
    assert not any(p.exists() for p in (config, unit, dependency))
    assert existing.read_text() == "unrelated"
    assert states[cli.BOT_SERVICE] == "active"


def test_disable_keeps_previous_http_proxies_and_preserves_unrelated_services(setup):
    base, units, env, config, unit, dependency, states, calls = setup
    cli.reconfigure(base, units, LINK)
    before = dotenv_values(env)
    cli.reconfigure(base, units, None)
    assert dotenv_values(env) == {**before, "BOT_VLESS_URL": "", "BOT_VPN_PROXY": ""}
    assert not config.exists() and not dependency.exists()
    assert states[cli.VPN_SERVICE] == "inactive"
    assert states[cli.BOT_SERVICE] == "active"


def test_never_starts_an_intentionally_stopped_bot(setup):
    base, units, env, config, unit, dependency, states, calls = setup
    states[cli.BOT_SERVICE] = "inactive"
    cli.reconfigure(base, units, LINK)
    assert ("start", cli.BOT_SERVICE) not in calls
    assert states[cli.VPN_SERVICE] == states[cli.BOT_SERVICE] == "inactive"


def test_invalid_link_is_rejected_before_stopping_any_service(setup):
    base, units, env, config, unit, dependency, states, calls = setup
    original = env.read_bytes()
    with pytest.raises(ValueError):
        cli.reconfigure(base, units, "invalid secret")
    assert calls == []
    assert env.read_bytes() == original


def test_status_never_prints_uri_or_local_password(setup, capsys):
    base, units, env, config, unit, dependency, states, calls = setup
    cli.reconfigure(base, units, LINK)
    capsys.readouterr()
    cli.status(base)
    output = capsys.readouterr().out
    assert "VLESS: настроен" in output
    assert LINK not in output and LOCAL not in output and "test-password" not in output


async def test_read_only_checks_and_rotated_cookies(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN=123456789:TEST_ONLY_TOKEN\nADMIN_ID=100\n", encoding="utf-8")
    calls = []

    async def check(settings):
        calls.append(settings.bot_vless_url.get_secret_value())
        return {"PLAYEROK_COOKIES": "access=new"}

    await cli.verify(env, checks=(("Playerok", check),))
    assert dotenv_values(env)["PLAYEROK_COOKIES"] == "access=new"
    assert calls == [""]


@pytest.mark.skipif(not shutil.which("bash"), reason="Bash is not installed")
@pytest.mark.parametrize("arguments, expected", [
    (["vless"], "set"),
    (["vless", "set"], "set"),
    (["vless", "status"], "status"),
    (["vless", "off"], "off"),
])
def test_shell_entrypoint_passes_only_action(tmp_path, arguments, expected):
    stub = tmp_path / "python"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    stub.chmod(0o700)
    wrapper = tmp_path / "buh"
    source = (Path(__file__).resolve().parents[1] / "deploy/buh").read_text()
    wrapper.write_text(source.replace("/opt/playerok-analytics/.venv/bin/python", str(stub)))
    runner = ["bash", "-c", 'sudo(){ [[ "$1" != -- ]] || shift; "$@"; }; export -f sudo; bash "$@"', "--"]
    result = subprocess.run([*runner, str(wrapper), *arguments], capture_output=True, text=True, env=os.environ.copy())
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["-I", "-m", "salesbot.vless_cli", expected]


def test_shell_rejects_link_in_command_line():
    wrapper = Path(__file__).resolve().parents[1] / "deploy/buh"
    result = subprocess.run(["bash", str(wrapper), "vless", LINK], capture_output=True, text=True)
    assert result.returncode == 2
    assert LINK not in result.stderr
