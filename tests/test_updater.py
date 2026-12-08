import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from deploy import update


@pytest.fixture
def installation(tmp_path, monkeypatch):
    base, units, lib = tmp_path / "app", tmp_path / "units", tmp_path / "lib"
    source, cli = tmp_path / "source", tmp_path / "bin/buh"
    (base / "salesbot").mkdir(parents=True)
    (base / ".venv").mkdir()
    (base / ".venv/old-dependency").write_text("old environment")
    (base / "salesbot/main.py").write_text("old code")
    (base / ".release").write_text("old\n")
    (base / ".release-files").write_text(json.dumps(["salesbot/main.py"]))
    (base / ".env").write_text("private settings remain unchanged")
    (base / "vpn").mkdir()
    (base / "vpn/client.json").write_text("existing private VLESS configuration")
    units.mkdir()
    (units / "xray.service").write_text("existing relay node")
    (base / "data").mkdir()
    database = base / "data/analytics.sqlite3"
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE totals(amount INTEGER)")
        conn.execute("INSERT INTO totals VALUES (12345)")
        conn.execute("PRAGMA user_version=1")
    (source / "salesbot").mkdir(parents=True)
    (source / "salesbot/main.py").write_text("new code")
    (source / "deploy").mkdir()
    files = ["salesbot/main.py"]
    for name in (update.SERVICE, "buh-update.service", "buh-update.timer", "update.py", "update-run.sh", "buh"):
        path = source / "deploy" / name
        path.write_text("new managed file " + name)
        files.append("deploy/" + name)
    updater = update.Updater(base, units, lib, cli)
    candidate = updater.work / "venv-new"
    candidate.mkdir()
    (candidate / "new-dependency").write_text("new environment")
    commands = []

    def run(command, **kwargs):
        command = list(map(str, command))
        commands.append(command)
        return NS(returncode=0, stdout=str(database) + "\n")

    monkeypatch.setattr(update, "run", run)
    monkeypatch.setattr(update.time, "sleep", lambda *_: None)
    monkeypatch.setattr(updater, "postflight", lambda: None)
    return updater, source, candidate, files, commands, database


def test_successful_update_replaces_code_and_preserves_private_state(installation, monkeypatch):
    updater, source, candidate, files, commands, database = installation
    switches = []
    # Systemd and the POSIX directory-symlink operation are mocked on this Windows host.
    monkeypatch.setattr(updater, "switch_venv", lambda *args: switches.append(args))
    updater.apply(source, candidate, "new", files)
    assert switches[0][0] == candidate
    assert (updater.base / "salesbot/main.py").read_text() == "new code"
    assert (updater.base / ".release").read_text() == "new\n"
    assert (updater.base / ".env").read_text() == "private settings remain unchanged"
    assert (updater.base / "vpn/client.json").read_text() == "existing private VLESS configuration"
    assert (updater.units / "xray.service").read_text() == "existing relay node"
    assert not updater.journal.exists()
    assert ["systemctl", "stop", update.SERVICE] in commands
    assert ["systemctl", "start", update.SERVICE] in commands
    assert all("xray.service" not in command for command in commands)
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT amount FROM totals").fetchone()[0] == 12345


def test_failed_environment_switch_restores_code_dependencies_and_database(installation, monkeypatch):
    updater, source, candidate, files, commands, database = installation

    def interrupted(new, previous, was_link):
        (updater.base / ".venv").rename(previous)
        raise OSError("simulated interruption before symlink creation")

    monkeypatch.setattr(updater, "switch_venv", interrupted)
    with pytest.raises(OSError, match="simulated"):
        updater.apply(source, candidate, "new", files)
    assert (updater.base / "salesbot/main.py").read_text() == "old code"
    assert (updater.base / ".venv/old-dependency").read_text() == "old environment"
    assert (updater.base / ".release").read_text() == "old\n"
    assert (updater.base / ".env").read_text() == "private settings remain unchanged"
    assert not candidate.exists()
    assert not updater.journal.exists()
    assert ["systemctl", "start", update.SERVICE] in commands
    backups = list((updater.work / "backups").glob("*/database.sqlite3"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as conn:
        assert conn.execute("SELECT amount FROM totals").fetchone()[0] == 12345


def test_updating_a_stopped_bot_does_not_start_it(installation, monkeypatch):
    updater, source, candidate, files, commands, _ = installation
    monkeypatch.setattr(updater, "active", lambda: False)
    monkeypatch.setattr(updater, "switch_venv", lambda *args: None)
    updater.apply(source, candidate, "new", files)
    assert (updater.base / ".release").read_text() == "new\n"
    assert ["systemctl", "start", update.SERVICE] not in commands
    assert ["systemctl", "stop", update.SERVICE] not in commands


def test_durable_journal_recovers_after_process_interruption(installation, monkeypatch):
    updater, source, candidate, files, commands, database = installation

    class PowerLoss(BaseException):
        pass

    original_restore = updater.restore

    def failed_switch(*args):
        raise PowerLoss()

    monkeypatch.setattr(updater, "switch_venv", failed_switch)
    monkeypatch.setattr(updater, "restore", lambda state: (_ for _ in ()).throw(PowerLoss()))
    with pytest.raises(PowerLoss):
        updater.apply(source, candidate, "new", files)
    assert updater.journal.exists()
    monkeypatch.setattr(updater, "restore", original_restore)
    updater.recover()
    assert not updater.journal.exists()
    assert (updater.base / "salesbot/main.py").read_text() == "old code"


def test_schema_change_does_not_overwrite_database_during_rollback(installation, monkeypatch):
    updater, source, candidate, files, commands, database = installation

    def changed_schema(*args):
        with sqlite3.connect(database) as conn:
            conn.execute("PRAGMA user_version=2")
            conn.execute("INSERT INTO totals VALUES (999)")
        raise RuntimeError("failed migration")

    monkeypatch.setattr(updater, "switch_venv", changed_schema)
    with pytest.raises(RuntimeError, match="схема БД изменилась"):
        updater.apply(source, candidate, "new", files)
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM totals").fetchone()[0] == 2
    assert ["systemctl", "start", update.SERVICE] not in commands
    assert updater.journal.exists()


@pytest.mark.parametrize(
    "relative",
    ["../existing-node/config.json", ".env", "data/analytics.sqlite3", "vpn/client.json", ".venv/bin/python"],
)
def test_update_cannot_replace_runtime_data_or_node_config(installation, relative):
    updater, *_ = installation
    with pytest.raises(RuntimeError, match="Недопустимый"):
        updater.path(relative)


def test_current_revision_does_not_install_or_restart_anything(installation, monkeypatch):
    updater, _, _, _, commands, _ = installation
    monkeypatch.setattr(update, "run", lambda *a, **kw: NS(stdout="old\trefs/heads/main\n", returncode=0))
    monkeypatch.setattr(updater, "prepare", lambda *a: pytest.fail("No new release"))
    updater.update()
    assert not commands


def test_timer_uses_requested_interval_and_separate_root_service():
    root = Path(__file__).resolve().parents[1]
    assert "OnUnitActiveSec=30min" in (root / "deploy/buh-update.timer").read_text()
    service = (root / "deploy/buh-update.service").read_text()
    assert "ExecStart=/usr/local/lib/buh/update-run.sh" in service
    assert "xray.service" not in service
