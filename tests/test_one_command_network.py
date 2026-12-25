"""One-command setup chooses/retries transport before live API calls."""
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import ClientDecodeError, TelegramForbiddenError
from aiogram.methods import GetMe
from dotenv import dotenv_values, set_key
from pydantic import SecretStr, ValidationError

from deploy import configure as installer
from salesbot.config import Settings, normalize_telegram_api_url
from salesbot.healthcheck import ConnectionCheckError, check_telegram
from salesbot.telegram_transport import create_bot
from tests.test_vpn import LINK, LOCAL

WORKER = "https://test-worker.example.workers.dev"


def make_env(tmp_path):
    p = tmp_path / ".env"
    p.write_text("TELEGRAM_BOT_TOKEN=123456789:TEST_ONLY_TOKEN\nADMIN_ID=100\n", encoding="utf-8")
    return p


@pytest.mark.parametrize("value", ["http://x.test", "https://u:pass@x.test", "https://x.test/bot123/token",
                                    "https://x.test/?key=secret", "https://x.test/#secret", "https://x.test:0"])
def test_unsafe_worker_base_rejected_without_logging(value):
    with pytest.raises(ValueError) as error:
        normalize_telegram_api_url(value)
    assert value not in str(error.value)


async def test_worker_url_used_for_methods_files_and_proxies(settings):
    config = Settings(_env_file=None, telegram_bot_token=settings.telegram_bot_token, admin_id=100,
                      telegram_api_url="test-worker.example.workers.dev/", telegram_proxy="http://192.0.2.1:8080")
    bot = create_bot(config)
    try:
        assert bot.session.api.api_url("test", "getMe") == WORKER + "/bottest/getMe"
        assert bot.session.api.file_url("test", "a/b.png") == WORKER + "/file/bottest/a/b.png"
        assert bot.session.proxy == "http://192.0.2.1:8080"
    finally:
        await bot.session.close()


def test_invalid_env_worker_base_fails_validation():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, telegram_bot_token="123456789:TEST_ONLY_TOKEN", admin_id=100,
                 telegram_api_url="http://example.test")


def test_setup_transports_prompt_before_check_and_keep_secrets(tmp_path, capsys):
    env = make_env(tmp_path)
    answers = iter(["vless://invalid-secret", LINK, "http://insecure.example", WORKER])
    prompts = []
    def ask(label, secret):
        prompts.append((label, secret))
        return next(answers)
    installer.configure_network_options(env, prompt=ask)
    assert prompts[0][1] is True and prompts[1][1] is True
    assert dotenv_values(env)["BOT_VLESS_URL"] == LINK
    assert dotenv_values(env)["TELEGRAM_API_URL"] == WORKER
    events = []
    def setup(path, link):
        assert link == LINK
        events.append("vpn")
        set_key(path, "BOT_VPN_PROXY", LOCAL)
    async def check(settings):
        events.append("api")
        assert settings.proxy_for("Telegram") == LOCAL
        assert settings.telegram_api_url.get_secret_value() == WORKER
    installer.verify_connections(env, checks=(("Telegram", check), ("Playerok", check), ("HoldBoost", check)), vpn_setup=setup)
    assert events == ["vpn", "api", "api", "api"]
    output = capsys.readouterr()
    assert "invalid-secret" not in output.out + output.err


def test_existing_options_preserved_and_no_prompt(tmp_path):
    env = make_env(tmp_path)
    set_key(env, "TELEGRAM_API_URL", WORKER)
    set_key(env, "BOT_VLESS_URL", LINK)
    old = env.read_bytes()
    installer.configure_network_options(env, prompt=lambda *_: pytest.fail("must keep saved settings"))
    assert env.read_bytes() == old


def test_worker_can_be_entered_after_telegram_timeout(tmp_path):
    env = make_env(tmp_path)
    events = []
    async def check(settings):
        value = settings.telegram_api_url.get_secret_value()
        events.append(value)
        if not value:
            raise ConnectionCheckError("timeout", can_try_proxy=True)
    installer.verify_connections(env, prompt=lambda *_: WORKER, checks=(("Telegram", check),))
    assert events == ["", WORKER]
    assert dotenv_values(env)["TELEGRAM_API_URL"] == WORKER


def test_repeated_vless_switches_really_call_setup_and_off(tmp_path):
    env = make_env(tmp_path)
    link2 = LINK.replace("192.0.2.10", "192.0.2.20")
    answers = iter([LINK, link2, "vless=-"])
    applied = []
    def setup(path, link):
        applied.append(link)
        set_key(path, "BOT_VLESS_URL", link)
        set_key(path, "BOT_VPN_PROXY", LOCAL)
    def off(path):
        applied.append("off")
        set_key(path, "BOT_VLESS_URL", "")
        set_key(path, "BOT_VPN_PROXY", "")
    async def check(_):
        if len(applied) < 3:
            raise ConnectionCheckError("timeout", can_try_proxy=True)
    installer.verify_connections(env, prompt=lambda *_: next(answers), checks=(("Telegram", check),),
                                 vpn_setup=setup, vpn_off=off)
    assert applied == [LINK, link2, "off"]
    assert not dotenv_values(env)["BOT_VLESS_URL"]


async def test_worker_403_can_be_reconfigured(settings, monkeypatch):
    settings.telegram_api_url = SecretStr(WORKER)
    from types import SimpleNamespace
    bot = SimpleNamespace(get_me=AsyncMock(side_effect=TelegramForbiddenError(method=GetMe(), message="Forbidden")),
                          session=SimpleNamespace(close=AsyncMock()))
    monkeypatch.setattr("salesbot.healthcheck.create_bot", lambda _: bot)
    with pytest.raises(ConnectionCheckError) as caught:
        await check_telegram(settings)
    assert caught.value.can_try_proxy
    bot.session.close.assert_awaited_once()


def test_install_entry_point_offers_initial_network_before_verification(monkeypatch, tmp_path):
    env = make_env(tmp_path)
    events = []
    monkeypatch.setattr(installer.sys, "argv", ["configure.py", str(env), "--network-setup"])
    monkeypatch.setattr(installer, "has_terminal", lambda: True)
    monkeypatch.setattr(installer, "configure", lambda *a, **k: events.append("credentials"))
    monkeypatch.setattr(installer, "configure_network_options", lambda *a: events.append("transports"))
    monkeypatch.setattr(installer, "verify_connections", lambda *a: events.append("verify"))
    installer.main()
    assert events == ["credentials", "transports", "verify"]


def test_initial_vpn_failure_can_be_replaced_without_editing_env(tmp_path, capsys):
    env = make_env(tmp_path)
    set_key(env, "BOT_VLESS_URL", LINK)
    replacement = LINK.replace("192.0.2.10", "192.0.2.20")
    applied = []
    def setup(path, link):
        applied.append(link)
        if len(applied) == 1:
            raise RuntimeError("secret-should-not-leak" + link)
        set_key(path, "BOT_VLESS_URL", link)
        set_key(path, "BOT_VPN_PROXY", LOCAL)
    async def check(settings):
        assert settings.proxy_for("Telegram") == LOCAL
    installer.verify_connections(env, checks=(("Telegram", check),), prompt=lambda *_: replacement, vpn_setup=setup)
    assert applied == [LINK, replacement]
    result = capsys.readouterr()
    assert "secret-should-not-leak" not in result.out + result.err
    assert dotenv_values(env)["BOT_VLESS_URL"] == replacement


@pytest.mark.parametrize("body", ["Forbidden", b"Forbidden", "403 Forbidden", "<html>private-response-secret</html>"])
async def test_worker_plain_text_or_html_can_be_reconfigured(settings, monkeypatch, capsys, body):
    settings.telegram_api_url = SecretStr(WORKER)
    from types import SimpleNamespace
    error = ClientDecodeError("Failed to decode object", ValueError("private-decoder-secret"), body)
    bot = SimpleNamespace(get_me=AsyncMock(side_effect=error), session=SimpleNamespace(close=AsyncMock()))
    monkeypatch.setattr("salesbot.healthcheck.create_bot", lambda _: bot)
    with pytest.raises(ConnectionCheckError) as caught:
        await check_telegram(settings)
    assert caught.value.can_try_proxy
    diagnostic = str(caught.value)
    assert "api=-" in diagnostic
    assert "private-response-secret" not in diagnostic
    assert "private-decoder-secret" not in diagnostic
    assert "BOT_TOKEN" in diagnostic if body in ("Forbidden", b"Forbidden", "403 Forbidden") else True
    bot.session.close.assert_awaited_once()
    result = capsys.readouterr()
    assert "private-decoder-secret" not in result.out + result.err


def test_worker_plain_forbidden_can_switch_to_official_api_without_losing_vless(tmp_path, monkeypatch):
    from types import SimpleNamespace
    env = make_env(tmp_path)
    set_key(env, "TELEGRAM_API_URL", WORKER)
    set_key(env, "BOT_VLESS_URL", LINK)
    events = []
    def setup(path, link):
        assert link == LINK
        set_key(path, "BOT_VPN_PROXY", LOCAL)
    def create(settings):
        events.append((settings.telegram_api_url.get_secret_value(), settings.proxy_for("Telegram")))
        exc = ClientDecodeError("Failed to decode object", ValueError("bad JSON"), "Forbidden")
        return SimpleNamespace(
            get_me=AsyncMock(side_effect=exc if settings.telegram_api_url.get_secret_value() else None),
            session=SimpleNamespace(close=AsyncMock()),
        )
    monkeypatch.setattr("salesbot.healthcheck.create_bot", create)
    installer.verify_connections(env, checks=(("Telegram", check_telegram),), prompt=lambda *_: "api=-", vpn_setup=setup)
    assert events == [(WORKER, LOCAL), ("", LOCAL)]
    assert dotenv_values(env)["BOT_VLESS_URL"] == LINK
    assert dotenv_values(env)["TELEGRAM_API_URL"] == ""
