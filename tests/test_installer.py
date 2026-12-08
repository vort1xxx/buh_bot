import io
import os
import shutil
import subprocess
from contextlib import nullcontext
from pathlib import Path

import pytest
from dotenv import dotenv_values

from deploy.configure import (
    configure,
    cookie_header,
    normalize_token,
    proxy_url,
    terminal_prompt,
    token_error,
    verify_connections,
)
from salesbot.healthcheck import ConnectionCheckError

ROOT = Path(__file__).resolve().parents[1]
GIT_BASH = Path("C:/Program Files/Git/bin/bash.exe")
BASH = str(GIT_BASH) if os.name == "nt" and GIT_BASH.exists() else shutil.which("bash")


def test_tty_prompt_is_visible_before_waiting_for_input(monkeypatch):
    raw = io.BytesIO()
    output = io.TextIOWrapper(raw, encoding="utf-8", line_buffering=True)
    label = "Ваш числовой Telegram ADMIN_ID: "

    class Input(io.StringIO):
        def readline(self):
            # This tests real line buffering, as with /dev/tty opened using buffering=1.
            assert raw.getvalue().decode("utf-8").endswith(label), "The prompt is still buffered"
            return super().readline()

    source = Input("123456789\n")

    def open_tty(path, mode="r", **kwargs):
        assert path == "/dev/tty"
        return nullcontext(output if mode == "w" else source)

    monkeypatch.setattr("builtins.open", open_tty)
    assert terminal_prompt(label) == "123456789"
    assert raw.getvalue().decode("utf-8").endswith("\n")
    output.close()


@pytest.mark.parametrize(
    "value",
    [
        " 123456789:TEST_ONLY_TOKEN \n",
        "'123456789:TEST_ONLY_TOKEN'",
        'TELEGRAM_BOT_TOKEN="123456789:TEST_ONLY_TOKEN"',
        "\ufeff123456789:TEST_ONLY_TOKEN",
        "\x1b[200~123456789:TEST_ONLY_TOKEN\x1b[201~",
    ],
)
def test_pasted_token_is_normalized_without_changing_secret(value):
    assert normalize_token(value) == "123456789:TEST_ONLY_TOKEN"
    assert token_error(normalize_token(value)) is None


@pytest.mark.parametrize(
    "value,diagnosis",
    [
        ("", "пустой ввод"),
        ("123456789:TEST ONLY TOKEN", "пробел"),
        ("123456789TEST_ONLY_TOKEN", "двоеточия"),
        ("username:TEST_ONLY_TOKEN", "числовой ID"),
        ("123456789:", "секретной части"),
        ("123456789:TEST\u200b_ONLY_TOKEN", "невидимые"),
    ],
)
def test_rejected_token_reports_reason_without_showing_secret(value, diagnosis):
    message = token_error(value)
    assert diagnosis in message
    assert "TEST_ONLY_TOKEN" not in message


def test_full_env_assignment_is_accepted_by_interactive_setup(tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_text("ADMIN_ID=100\nPLAYEROK_TOKEN=playerok\nHOLDBOOST_API_KEY=holdboost\n", encoding="utf-8")
    answers = iter(["", 'TELEGRAM_BOT_TOKEN="123456789:TEST_ONLY_TOKEN"'])
    configure(env, prompt=lambda *args: next(answers))
    assert dotenv_values(env)["TELEGRAM_BOT_TOKEN"] == "123456789:TEST_ONLY_TOKEN"
    output = capsys.readouterr()
    assert "пустой ввод" in output.err
    assert "Формат токена принят" in output.out
    assert "TEST_ONLY_TOKEN" not in output.out + output.err


def test_new_install_prompts_and_quotes_secret_without_shell_evaluation(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_PATH", raising=False)
    monkeypatch.delenv("LOG_DIRECTORY", raising=False)
    env = tmp_path / ".env"
    shutil.copyfile(ROOT / ".env.example", env)
    answers = iter(
        [
            "not-a-token",
            "123456789:TEST_ONLY_TOKEN",
            "-5",
            "100",
            "access=hello; refresh=it's-$value-$(printf bad)",
            "",
            "holdboost-test",
            "Mozilla/5.0 Test",
            "-1001234567890",
        ]
    )
    configure(env, fresh=True, prompt=lambda *args: next(answers))
    result = dotenv_values(env)
    assert result["ADMIN_ID"] == "100"
    assert result["PLAYEROK_COOKIES"] == "access=hello; refresh=it's-$value-$(printf bad)"
    assert result["HOLDBOOST_API_KEY"] == "holdboost-test"
    assert result["PLAYEROK_USER_AGENT"] == "Mozilla/5.0 Test"
    assert result["REPORT_CHAT_ID"] == "-1001234567890"


def test_update_reuses_existing_settings_without_prompting(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_PATH", raising=False)
    monkeypatch.delenv("LOG_DIRECTORY", raising=False)
    env = tmp_path / ".env"
    env.write_text(
        "TELEGRAM_BOT_TOKEN='123456789:TEST_ONLY_TOKEN'\nADMIN_ID=100\n"
        "PLAYEROK_TOKEN=keep-existing-token\nHOLDBOOST_API_KEY=existing-key\nREPORT_TIME=15:30\n",
        encoding="utf-8",
    )
    before = env.read_bytes()

    def no_prompt(*args):
        pytest.fail("Existing configuration must not prompt")

    configure(env, prompt=no_prompt)
    assert env.read_bytes() == before


def test_paths_outside_systemd_writable_directories_rejected(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_PATH", raising=False)
    env = tmp_path / ".env"
    env.write_text(
        "TELEGRAM_BOT_TOKEN='123456789:TEST_ONLY_TOKEN'\nADMIN_ID=100\n"
        "PLAYEROK_TOKEN=test\nHOLDBOOST_API_KEY=test\nDATABASE_PATH=../outside.db\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="data"):
        configure(env)


def test_token_and_protective_cookies_are_combined_on_first_install(tmp_path):
    env = tmp_path / ".env"
    shutil.copyfile(ROOT / ".env.example", env)
    answers = iter(
        ["123456789:TEST_ONLY_TOKEN", "100", "__ddg5_=guard-value", "playerok-token", "holdboost-key", "", ""]
    )
    configure(env, fresh=True, prompt=lambda *args: next(answers))
    values = dotenv_values(env)
    assert values["PLAYEROK_TOKEN"] == "playerok-token"
    assert values["PLAYEROK_COOKIES"] == "token=playerok-token; __ddg5_=guard-value"


def test_missing_credentials_are_requested_when_resuming_install(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN='123456789:TEST_ONLY_TOKEN'\nADMIN_ID=100\n", encoding="utf-8")
    answers = iter(["__ddg5_=not-an-auth-cookie", "", "Cookie: token=real-session; optional=", "key"])
    configure(env, prompt=lambda *args: next(answers))
    assert dotenv_values(env)["PLAYEROK_COOKIES"] == "token=real-session; optional="
    assert dotenv_values(env)["HOLDBOOST_API_KEY"] == "key"


@pytest.mark.parametrize("wrapper", ["{}", "Cookie: {}", '"{}"', "\x1b[200~{}\x1b[201~"])
def test_cookie_editor_header_string_preserves_complete_cookie_values(wrapper):
    header = "token=opaque==; access=abc.def; refresh=xyz%2F123; __ddg5_=guard; optional="
    assert cookie_header(wrapper.format(header)) == header


@pytest.mark.parametrize(
    "value", ['[{"name":"token","value":"value"}]', "# Netscape HTTP Cookie File", "token=abc\nrefresh=xyz"]
)
def test_wrong_cookie_export_format_explains_header_string_import(value):
    with pytest.raises(ValueError, match="Export → HeaderString"):
        cookie_header(value)


def test_cookie_editor_import_does_not_ask_for_separate_playerok_token(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "TELEGRAM_BOT_TOKEN='123456789:TEST_ONLY_TOKEN'\nADMIN_ID=100\nHOLDBOOST_API_KEY=key\n",
        encoding="utf-8",
    )
    labels = []
    header = "__ddg5_=guard; access=access-value; refresh=refresh-value"

    def prompt(label, secret):
        labels.append(label)
        assert secret is True
        return header

    configure(env, prompt=prompt)
    assert len(labels) == 1
    assert "Cookie-Editor → Export → HeaderString" in labels[0]
    assert dotenv_values(env)["PLAYEROK_COOKIES"] == header
    assert not dotenv_values(env).get("PLAYEROK_TOKEN")


@pytest.mark.parametrize(
    "value",
    ["socks5://host:1080", "http://host", "http://host:bad", "http://host:0", "http://host:8080/path"],
)
def test_bad_proxy_is_rejected_without_echoing_credentials(value):
    with pytest.raises(ValueError):
        proxy_url(value)


def test_connection_probe_requests_proxy_and_persists_rotated_cookies(tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN='123456789:TEST_ONLY_TOKEN'\nADMIN_ID=100\n", encoding="utf-8")
    calls = []

    async def check(settings):
        proxy = settings.playerok_proxy.get_secret_value()
        calls.append(proxy)
        if not proxy:
            raise ConnectionCheckError("Защита Playerok", can_try_proxy=True)
        return {"PLAYEROK_COOKIES": "access=new-access; refresh=new-refresh"}

    answers = iter(["socks5://host:1080", "user:password@192.0.2.10:8080"])
    verify_connections(env, prompt=lambda *args: next(answers), checks=(("Playerok", check),))
    assert calls == ["", "http://user:password@192.0.2.10:8080"]
    assert dotenv_values(env)["PLAYEROK_PROXY"] == calls[-1]
    assert dotenv_values(env)["PLAYEROK_COOKIES"] == "access=new-access; refresh=new-refresh"
    output = capsys.readouterr()
    assert "password" not in output.out
    assert "new-refresh" not in output.out + output.err


def test_connection_success_does_not_request_proxy(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN='123456789:TEST_ONLY_TOKEN'\nADMIN_ID=100\n", encoding="utf-8")

    async def check(settings):
        return None

    def no_prompt(*args):
        pytest.fail("Proxy is not required")

    verify_connections(
        env, prompt=no_prompt, checks=(("Telegram", check), ("Playerok", check), ("HoldBoost", check))
    )


def test_authorization_error_does_not_request_proxy(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN='123456789:TEST_ONLY_TOKEN'\nADMIN_ID=100\n", encoding="utf-8")

    async def check(settings):
        raise ConnectionCheckError("Неверный токен")

    def no_prompt(*args):
        pytest.fail("An invalid token should not trigger a proxy prompt")

    with pytest.raises(RuntimeError, match="не пройдена"):
        verify_connections(env, prompt=no_prompt, checks=(("Playerok", check),))


def test_proxy_prompt_can_be_cancelled_without_successful_install(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN='123456789:TEST_ONLY_TOKEN'\nADMIN_ID=100\n", encoding="utf-8")

    async def check(settings):
        raise ConnectionCheckError("Сеть недоступна", can_try_proxy=True)

    with pytest.raises(RuntimeError, match="сервис не запускается"):
        verify_connections(env, prompt=lambda *args: "", checks=(("Playerok", check),))


def test_telegram_proxy_recovery_uses_its_own_setting(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "TELEGRAM_BOT_TOKEN='123456789:TEST_ONLY_TOKEN'\nADMIN_ID=100\nPLAYEROK_PROXY=http://192.0.2.1:8080\n",
        encoding="utf-8",
    )
    calls = []

    async def check(settings):
        proxy = settings.telegram_proxy.get_secret_value()
        calls.append(proxy)
        if not proxy:
            raise ConnectionCheckError("Telegram: timeout", can_try_proxy=True)

    def prompt(label, secret):
        assert "для Telegram" in label
        return "http://192.0.2.2:8080"

    verify_connections(env, prompt=prompt, checks=(("Telegram", check),))
    values = dotenv_values(env)
    assert calls == ["", "http://192.0.2.2:8080"]
    assert values["TELEGRAM_PROXY"] == "http://192.0.2.2:8080"
    assert values["PLAYEROK_PROXY"] == "http://192.0.2.1:8080"


def bash(script, *args):
    return subprocess.run(
        [BASH, "-c", script, "installer-test", *map(str, args)],
        cwd=ROOT,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
    )


@pytest.mark.skipif(not BASH, reason="Bash is not installed")
def test_shell_syntax_and_help():
    result = bash(
        "bash -n install.sh && bash -n deploy/buh && bash install.sh --help && bash deploy/buh --help && cat install.sh | bash -s -- --help"
    )
    assert result.returncode == 0, result.stderr
    assert "--local" in result.stdout


@pytest.mark.skipif(not BASH, reason="Bash is not installed")
@pytest.mark.parametrize(
    "action,expected",
    [
        ("start", "systemctl start playerok-analytics.service"),
        ("stop", "systemctl stop playerok-analytics.service"),
        ("restart", "systemctl restart playerok-analytics.service"),
        ("status", "systemctl status --no-pager --full playerok-analytics.service"),
        ("log", "journalctl --unit=playerok-analytics.service --lines=100 --follow --no-pager"),
    ],
)
def test_buh_dispatches_requested_command_without_touching_host(action, expected):
    result = bash(
        """
        systemctl() { printf 'systemctl %s\n' "$*"; }
        journalctl() { printf 'journalctl %s\n' "$*"; }
        sudo() { [[ "$1" != -- ]] || shift; "$@"; }
        export -f systemctl journalctl sudo
        bash deploy/buh "$1"
    """,
        action,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected


@pytest.mark.skipif(not BASH, reason="Bash is not installed")
def test_buh_preserves_stopped_status_and_rejects_extra_arguments():
    result = bash("""
        systemctl() { return 3; }
        sudo() { [[ "$1" != -- ]] || shift; "$@"; }
        export -f systemctl sudo
        bash deploy/buh status
    """)
    assert result.returncode == 3
    assert bash("bash deploy/buh start unexpected").returncode == 2


@pytest.mark.skipif(not BASH, reason="Bash is not installed")
def test_installer_mocked_update_keeps_data_and_creates_service_and_cli(tmp_path):
    # Real file copying and service/CLI installation, mocked root, package managers,
    # Python installation and systemctl. Every writable path stays inside tmp_path.
    result = bash(
        """
        source install.sh
        test_root="$1"
        INSTALL_DIR="$test_root/app"
        SERVICE_PATH="$test_root/playerok-analytics.service"
        COMMAND_PATH="$test_root/buh"
        SCRIPT_DIR="$test_root/source"
        mkdir -p "$SCRIPT_DIR/deploy" "$INSTALL_DIR/data" "$INSTALL_DIR/logs"
        cp pyproject.toml .env.example "$SCRIPT_DIR/"
        cp deploy/configure.py deploy/buh deploy/playerok-analytics.service deploy/buh-vpn.service deploy/update.py deploy/update-run.sh deploy/buh-update.service deploy/buh-update.timer "$SCRIPT_DIR/deploy/"
        printf 'do not overwrite\n' > "$INSTALL_DIR/.env"
        printf 'private database\n' > "$INSTALL_DIR/data/analytics.sqlite3"
        printf 'repository-env-must-not-overwrite\n' > "$SCRIPT_DIR/.env"
        started=1
        check_host() { :; }
        install_system_dependencies() { :; }
        prepare_user() { :; }
        chown() { :; }
        sleep() { :; }
        install() {
            local directories=0
            local filtered=()
            while (( $# )); do
                case "$1" in
                    -d) directories=1; shift ;;
                    -m|-o|-g) shift 2 ;;
                    *) filtered+=("$1"); shift ;;
                esac
            done
            # MSYS cannot apply Linux ownership/modes to Windows temporary files.
            if (( directories )); then
                mkdir -p -- "${filtered[@]}"
            else
                cp -- "${filtered[@]}"
            fi
        }
        systemctl() {
            printf '%s\n' "$*" >> "$test_root/systemctl.calls"
            case "$1" in
                is-active) (( started == 1 )) ;;
                stop) started=0 ;;
                restart) started=1 ;;
            esac
            return 0
        }
        install_python_dependencies() { [[ $started == 0 ]]; }
        configure_bot() { :; }
        install_updater() { :; }
        main --local
    """,
        tmp_path.as_posix(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "app/.env").read_text() == "do not overwrite\n"
    assert (tmp_path / "app/data/analytics.sqlite3").read_text() == "private database\n"
    assert (tmp_path / "playerok-analytics.service").read_bytes() == (
        ROOT / "deploy/playerok-analytics.service"
    ).read_bytes()
    assert (tmp_path / "buh").read_bytes() == (ROOT / "deploy/buh").read_bytes()
    calls = (tmp_path / "systemctl.calls").read_text().splitlines()
    assert calls.index("stop playerok-analytics.service") < calls.index("restart playerok-analytics.service")
    assert "enable playerok-analytics.service" in calls
