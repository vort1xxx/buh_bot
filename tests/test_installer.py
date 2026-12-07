import os
import shutil
import subprocess
from pathlib import Path

import pytest
from dotenv import dotenv_values

from deploy.configure import configure

ROOT = Path(__file__).resolve().parents[1]
GIT_BASH = Path("C:/Program Files/Git/bin/bash.exe")
BASH = str(GIT_BASH) if os.name == "nt" and GIT_BASH.exists() else shutil.which("bash")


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
            "holdboost-test",
        ]
    )
    configure(env, fresh=True, prompt=lambda *args: next(answers))
    result = dotenv_values(env)
    assert result["ADMIN_ID"] == "100"
    assert result["PLAYEROK_COOKIES"] == "access=hello; refresh=it's-$value-$(printf bad)"
    assert result["HOLDBOOST_API_KEY"] == "holdboost-test"


def test_update_reuses_existing_settings_without_prompting(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_PATH", raising=False)
    monkeypatch.delenv("LOG_DIRECTORY", raising=False)
    env = tmp_path / ".env"
    env.write_text(
        "TELEGRAM_BOT_TOKEN='123456789:TEST_ONLY_TOKEN'\nADMIN_ID=100\n"
        "PLAYEROK_TOKEN=keep-existing-token\nREPORT_TIME=15:30\n",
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
        "TELEGRAM_BOT_TOKEN='123456789:TEST_ONLY_TOKEN'\nADMIN_ID=100\nDATABASE_PATH=../outside.db\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="data"):
        configure(env)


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
        cp deploy/configure.py deploy/buh deploy/playerok-analytics.service "$SCRIPT_DIR/deploy/"
        printf 'do not overwrite\n' > "$INSTALL_DIR/.env"
        printf 'private database\n' > "$INSTALL_DIR/data/analytics.sqlite3"
        printf 'repository-env-must-not-overwrite\n' > "$SCRIPT_DIR/.env"
        started=1
        check_host() { :; }
        install_system_dependencies() { :; }
        prepare_user() { :; }
        chown() { :; }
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
