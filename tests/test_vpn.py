import hashlib
import io
import json
import subprocess
import sys
import zipfile
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from dotenv import set_key
from pydantic import SecretStr

import salesbot.vpn as vpn
from deploy.configure import verify_connections
from salesbot.healthcheck import ConnectionCheckError
from salesbot.integrations.holdboost import HoldboostClient
from salesbot.telegram_transport import create_bot
from salesbot.vpn import parse_vless, xray_config

LINK = (
    "vless://11111111-1111-4111-8111-111111111111@192.0.2.10:443?"
    "encryption=none&type=tcp&security=reality&sni=test-www.example.org&fp=firefox&pbk="
    + "A" * 43
    + "&sid=0123456789abcdef&spx=/example#label"
)
LOCAL = "http://buh:test-password@127.0.0.1:18089"


def test_reality_link_maps_all_parameters_without_republishing_description():
    node = parse_vless(LINK)
    assert node["serverName"] == "test-www.example.org"
    assert node["fingerprint"] == "firefox"
    assert node["spiderX"] == "/example"
    assert node["shortId"] == "0123456789abcdef"
    config = xray_config(LINK, 18089, "private-proxy-password")
    assert config["inbounds"][0]["listen"] == "127.0.0.1"
    assert config["inbounds"][0]["settings"]["accounts"][0]["pass"] == "private-proxy-password"
    assert len(config["outbounds"]) == 1
    assert config["outbounds"][0]["protocol"] == "vless"
    assert "routing" not in config
    assert "tun" not in json.dumps(config)
    assert "label" not in json.dumps(config)


def test_markdown_escaped_uri_is_accepted():
    escaped = LINK.replace("://", "\\://").replace(".org", "\\.org")
    assert parse_vless(escaped) == parse_vless(LINK)


@pytest.mark.parametrize(
    "link",
    [
        LINK.replace("security=reality", "security=none"),
        LINK.replace("type=tcp", "type=ws"),
        LINK.replace("sid=0123456789abcdef", "sid=nothex"),
        LINK + "&sni=another.example.org",  # fragment contains this: tested separately below
        "vless://private-identifier@192.0.2.10:443?security=reality",
    ],
)
def test_invalid_or_unsupported_vless_does_not_echo_credentials(link):
    # A query after a fragment is just a label, not a duplicate parameter.
    if link.endswith("&sni=another.example.org"):
        link = LINK.replace("#label", "&sni=another.example.org")
    with pytest.raises(ValueError) as caught:
        parse_vless(link)
    assert "private-identifier" not in str(caught.value)
    assert "11111111-1111" not in str(caught.value)


def test_all_bot_apis_use_same_local_vpn_and_do_not_fall_back(settings):
    settings.bot_vless_url = SecretStr(LINK)
    settings.bot_vpn_proxy = SecretStr(LOCAL)
    settings.telegram_proxy = SecretStr("http://192.0.2.20:8080")
    settings.playerok_proxy = SecretStr("http://192.0.2.30:8080")
    assert {settings.proxy_for(source) for source in ("Telegram", "Playerok", "HoldBoost")} == {LOCAL}
    settings.bot_vpn_proxy = SecretStr("")
    with pytest.raises(ValueError, match="Повторите установку"):
        settings.proxy_for("Telegram")


async def test_vpn_proxy_is_used_by_telegram_and_holdboost(settings, monkeypatch):
    settings.bot_vless_url = SecretStr(LINK)
    settings.bot_vpn_proxy = SecretStr(LOCAL)
    captured = {}

    class HTTP:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def aclose(self):
            pass

    monkeypatch.setattr("salesbot.integrations.holdboost.httpx.AsyncClient", HTTP)
    holdboost = HoldboostClient(settings)
    assert captured["proxy"] == LOCAL
    assert captured["trust_env"] is False
    bot = create_bot(settings)
    try:
        assert bot.session.proxy == LOCAL
    finally:
        await bot.session.close()
        await holdboost.close()


def test_installer_switches_to_vless_and_rechecks_every_api(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN=123456789:TEST_ONLY_TOKEN\nADMIN_ID=100\n", encoding="utf-8")
    calls, setup = [], []

    async def check(settings):
        proxy = settings.proxy_for("Telegram")
        calls.append(proxy)
        if not proxy:
            raise ConnectionCheckError("timeout", can_try_proxy=True)

    def prepare(path, link):
        setup.append(link)
        set_key(path, "BOT_VLESS_URL", link)
        set_key(path, "BOT_VPN_PROXY", LOCAL)

    verify_connections(
        env, prompt=lambda *_: LINK, checks=(("Telegram", check), ("HoldBoost", check)), vpn_setup=prepare
    )
    assert setup == [LINK]
    assert calls == [None, LOCAL, LOCAL]


def test_installer_restores_existing_bot_vpn_before_connecting(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN=123456789:TEST_ONLY_TOKEN\nADMIN_ID=100\n", encoding="utf-8")
    set_key(env, "BOT_VLESS_URL", LINK)
    events = []

    def prepare(path, link):
        events.append("vpn")
        set_key(path, "BOT_VPN_PROXY", LOCAL)

    async def check(settings):
        events.append("telegram")
        assert settings.proxy_for("Telegram") == LOCAL

    verify_connections(env, checks=(("Telegram", check),), vpn_setup=prepare)
    assert events == ["vpn", "telegram"]


def test_dedicated_unit_does_not_restart_or_reconfigure_existing_xray():
    unit = (Path(__file__).resolve().parents[1] / "deploy/buh-vpn.service").read_text()
    assert "/opt/playerok-analytics/bin/buh-xray" in unit
    assert "PartOf=playerok-analytics.service" in unit
    assert "xray.service" not in unit
    assert "/etc/xray" not in unit


def test_generated_config_accepted_by_real_xray_when_available(tmp_path):
    # Optional offline schema check with the separately downloaded test binary.
    binary = Path(__file__).resolve().parents[1] / ".reference/xray-check/xray.exe"
    if not binary.is_file():
        pytest.skip("Optional Xray test binary is not installed")
    config = tmp_path / "client.json"
    config.write_text(json.dumps(xray_config(LINK, 18089, "test-password")), encoding="utf-8")
    result = subprocess.run(
        [str(binary), "run", "-test", "-config", str(config)], capture_output=True, timeout=15
    )
    assert result.returncode == 0


def test_download_checks_hash_and_extracts_only_own_binary(tmp_path, monkeypatch):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("xray", b"test-binary")
        archive.writestr("../outside", b"must-not-be-extracted")
    data = stream.getvalue()
    monkeypatch.setattr(vpn.platform, "machine", lambda: "testarch")
    monkeypatch.setattr(vpn, "ASSETS", {"testarch": ("test.zip", hashlib.sha256(data).hexdigest())})
    monkeypatch.setattr(vpn, "urlopen", lambda *a, **kw: io.BytesIO(data))
    binary = vpn.install_xray(tmp_path)
    assert binary.read_bytes() == b"test-binary"
    assert not (tmp_path / "outside").exists()
    monkeypatch.setattr(vpn, "urlopen", lambda *a, **kw: pytest.fail("Pinned binary should be reused"))
    assert vpn.install_xray(tmp_path) == binary


def test_bad_download_hash_is_rejected_before_installation(tmp_path, monkeypatch):
    monkeypatch.setattr(vpn.platform, "machine", lambda: "testarch")
    monkeypatch.setattr(vpn, "ASSETS", {"testarch": ("test.zip", "0" * 64)})
    monkeypatch.setattr(vpn, "urlopen", lambda *a, **kw: io.BytesIO(b"tampered archive"))
    with pytest.raises(RuntimeError, match="Контрольная сумма"):
        vpn.install_xray(tmp_path)
    assert not (tmp_path / "bin/buh-xray").exists()


@pytest.mark.parametrize("old_proxy", [LOCAL, "", "http://127.0.0.1:bad"])
def test_setup_modifies_only_dedicated_service_and_preserves_existing_node(tmp_path, monkeypatch, old_proxy):
    base, units = tmp_path / "app", tmp_path / "units"
    (base / "deploy").mkdir(parents=True)
    units.mkdir()
    unit_text = (Path(__file__).resolve().parents[1] / "deploy/buh-vpn.service").read_text()
    (base / "deploy/buh-vpn.service").write_text(unit_text)
    existing = units / "xray.service"
    existing.write_text("existing relay node: do not change")
    env = base / ".env"
    env.write_text(f"BOT_VPN_PROXY={old_proxy}\n", encoding="utf-8")
    monkeypatch.setattr(vpn, "INSTALL_ROOT", base.resolve())
    monkeypatch.setattr(vpn, "SYSTEMD_ROOT", units)
    monkeypatch.setattr(vpn.platform, "system", lambda: "Linux")
    monkeypatch.setattr(vpn.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(vpn.os, "chown", lambda *args: None, raising=False)
    monkeypatch.setitem(sys.modules, "grp", NS(getgrnam=lambda *_: NS(gr_gid=0)))
    monkeypatch.setattr(vpn, "install_xray", lambda _: base / "bin/buh-xray")
    monkeypatch.setattr(vpn.socket, "create_connection", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(vpn.socket, "socket", lambda *a, **kw: nullcontext(NS(bind=lambda *_: None)))
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return NS(returncode=0)

    monkeypatch.setattr(vpn.subprocess, "run", run)
    vpn.setup_vpn(env, LINK)
    assert existing.read_text() == "existing relay node: do not change"
    assert (units / "buh-vpn.service").read_text() == unit_text
    assert (units / "playerok-analytics.service.d/buh-vpn.conf").exists()
    assert all("xray.service" not in command for command in calls)
    assert ["systemctl", "restart", "buh-vpn.service"] in calls
    assert ["systemctl", "restart", "playerok-analytics.service"] not in calls
    saved = json.loads((base / "vpn/client.json").read_text())
    password = saved["inbounds"][0]["settings"]["accounts"][0]["pass"]
    if old_proxy == LOCAL:
        assert password == "test-password"
    else:
        assert password and password != "test-password"
        assert ["systemctl", "stop", "buh-vpn.service"] in calls
