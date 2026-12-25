import sqlite3
import tarfile
import zipfile
from contextlib import closing
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from salesbot.database import Database
from salesbot.import_cli import archive_database, backup_and_merge, checked_source


def populate(path, day, revenue, expense=0, adjustment=0):
    db = Database(path)
    db.save_sources(day, SimpleNamespace(revenue=Decimal(revenue), operation_count=3, expense=Decimal(10)),
                    SimpleNamespace(expense=Decimal(20), completed_count=2))
    if expense:
        db.add_expense(day, "Тест", Decimal(expense))
    if adjustment:
        db.override(day, {"extra_adjustment": Decimal(adjustment)})
    db.close()


@pytest.mark.parametrize("kind", ["zip", "tar.gz", "sqlite3", "directory"])
def test_import_archive_preserves_current_and_manual_data(tmp_path, kind):
    old = tmp_path / "old" / "data" / "analytics.sqlite3"
    current = tmp_path / "new.sqlite3"
    day1, day2, day3 = date(2026, 11, 17), date(2026, 12, 17), date(2026, 12, 24)
    populate(old, day1, 20000, 400, 14)
    populate(old, day2, 1000, 3)
    populate(current, day2, 1100, 4)
    populate(current, day3, 500)
    archive = tmp_path / f"bot.{kind}"
    if kind == "zip":
        with zipfile.ZipFile(archive, "w") as file:
            file.write(old, "old-bot/data/analytics.sqlite3")
            file.writestr("old-bot/.env", "PRIVATE")
            file.writestr("../never-extract.txt", "PRIVATE")
    elif kind == "tar.gz":
        with tarfile.open(archive, "w:gz") as file:
            file.add(old, arcname="old-bot/data/analytics.sqlite3")
    elif kind == "sqlite3":
        archive = old
    else:
        archive = old.parent.parent

    for expected in [(1, 2, 1), (0, 0, 0)]:
        with archive_database(archive) as path, closing(checked_source(path)) as source:
            backup, counts, first, last = backup_and_merge(source, current, tmp_path / "backups")
        assert backup.exists()
        assert counts == expected
        assert first == day1
        assert last == str(day3)
        db = Database(current)
        assert db.get(day1)["extra_expense"] == 41400
        assert db.get(day2)["revenue"] == 110000
        assert db.get(day2)["extra_expense"] == 700
        assert db.get(day3)["revenue"] == 50000
        db.close()

    assert not (tmp_path / "never-extract.txt").exists()
    assert not (tmp_path / ".env").exists()


def test_import_wal_preserves_uncheckpointed_rows(tmp_path):
    old = tmp_path / "old.sqlite3"
    db = Database(old)
    db.conn.execute("PRAGMA wal_autocheckpoint=0")
    db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.add_expense(date(2026, 11, 17), "Тест", Decimal(414))
    archive = tmp_path / "old.zip"
    with zipfile.ZipFile(archive, "w") as file:
        file.write(old, "data/analytics.sqlite3")
        file.write(Path(str(old) + "-wal"), "data/analytics.sqlite3-wal")
    db.close()
    with archive_database(archive) as path, closing(checked_source(path)) as source:
        assert source.execute("SELECT amount FROM manual_expenses").fetchone()[0] == 41400


def test_bad_archive_and_ambiguous_db_refuse(tmp_path):
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as file:
        file.writestr("first.db", "bad")
        file.writestr("second.sqlite3", "bad")
    with pytest.raises(ValueError, match="одна база"):
        with archive_database(archive):
            pytest.fail("Ambiguous archive accepted")
    with sqlite3.connect(tmp_path / "unrelated.db") as db:
        db.execute("PRAGMA user_version=1")
    with pytest.raises(ValueError, match="обычную базу"):
        checked_source(tmp_path / "unrelated.db")


def test_failed_merge_leaves_existing_database_and_backup(tmp_path):
    old, current = tmp_path / "old.sqlite3", tmp_path / "new.sqlite3"
    day1, day2 = date(2026, 11, 17), date(2026, 12, 17)
    populate(old, day1, 20000, 414)
    populate(current, day2, 1100, 4)
    with sqlite3.connect(old) as db:
        db.execute("INSERT INTO daily_overrides VALUES (?,?,?,?)", (str(day1), "unknown", 1, "2026-12-24"))
    with closing(checked_source(old)) as source:
        with pytest.raises(ValueError, match="Неизвестный тип"):
            backup_and_merge(source, current, tmp_path / "backups")
    db = Database(current)
    assert db.first_day() == day2
    assert db.get(day2)["extra_expense"] == 400
    db.close()
    assert len(list((tmp_path / "backups").glob("*.sqlite3"))) == 1


@pytest.mark.parametrize("active, invalid", [(True, False), (False, False), (True, True)])
def test_run_import_service_state(tmp_path, monkeypatch, active, invalid):
    from salesbot import import_cli

    base = tmp_path / "installed"
    old = tmp_path / "old.sqlite3"
    current = base / "data" / "analytics.sqlite3"
    populate(old, date(2026, 11, 17), 20000, 414)
    populate(current, date(2026, 12, 17), 1100, 4)
    if invalid:
        with sqlite3.connect(old) as db:
            db.execute("INSERT INTO daily_overrides VALUES (?,?,?,?)", ("2026-11-17", "unknown", 1, "2026-12-24"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(import_cli, "BASE", base)
    monkeypatch.setattr(import_cli, "INSTALL_LOCK", tmp_path / "install.lock")
    monkeypatch.setattr(import_cli, "Settings", lambda: SimpleNamespace(database_path=current))
    calls = []

    def systemctl(command, **kwargs):
        calls.append(command[1])
        return SimpleNamespace(returncode=0 if active else 3)

    monkeypatch.setattr(import_cli.subprocess, "run", systemctl)
    if invalid:
        with pytest.raises(ValueError):
            import_cli.run_import(old)
    else:
        import_cli.run_import(old)
    assert calls == (["is-active", "stop", "start"] if active else ["is-active"])
    db = Database(current)
    assert db.first_day() == date(2026, 12, 17) if invalid else db.first_day() == date(2026, 11, 17)
    assert db.get(date(2026, 12, 17))["extra_expense"] == 400
    db.close()
