"""Recover analytics from an old bot archive without restoring code or credentials."""
import argparse
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import zipfile
from contextlib import closing, contextmanager
from datetime import date
from pathlib import Path, PurePosixPath

from salesbot.config import Settings
from salesbot.database import Database
from salesbot.domain import OVERRIDE_FIELDS

BASE = Path("/opt/playerok-analytics")
SERVICE = "playerok-analytics.service"
INSTALL_LOCK = Path("/run/lock/buh-install.lock")
LIMIT = 512 * 1024 * 1024
DAILY = (
    "day", "revenue", "operation_count", "playerok_expense", "holdboost_expense",
    "holdboost_completed", "extra_expense", "net_profit", "playerok_status",
    "holdboost_status", "sync_status", "last_error", "updated_at", "notified_at",
)
EXPENSE = ("day", "category", "amount", "note", "created_at", "deleted_at")
OVERRIDE = ("day", "field", "value", "updated_at")
TABLES = {"daily_stats": DAILY, "manual_expenses": EXPENSE, "daily_overrides": OVERRIDE}


class RecoveryError(ValueError):
    """A safe, actionable error message."""


def candidate(names):
    paths = [name for name in names if PurePosixPath(name.replace("\\", "/")).name.lower()
             .endswith((".sqlite3", ".sqlite", ".db"))]
    preferred = [name for name in paths if
                 PurePosixPath(name.replace("\\", "/")).parts[-2:] == ("data", "analytics.sqlite3")
                 and ".updates" not in PurePosixPath(name.replace("\\", "/")).parts]
    choices = preferred or paths
    if len(choices) != 1:
        raise RecoveryError("В архиве нужна одна база. Извлеките data/analytics.sqlite3 и файл -wal, если есть.")
    return choices[0]


def copy_limited(stream, destination, size):
    if not 0 <= size <= LIMIT:
        raise RecoveryError("Размер базы или WAL превышает 512 МиБ.")
    with stream, destination.open("wb") as target:
        shutil.copyfileobj(stream, target)
    if destination.stat().st_size != size:
        raise RecoveryError("Файл базы в архиве повреждён.")


@contextmanager
def archive_database(path):
    if path.is_file() and path.suffix.lower() in {".sqlite3", ".sqlite", ".db"}:
        yield path.resolve()
        return
    if path.is_dir():
        direct = path / "data" / "analytics.sqlite3"
        if not direct.is_file():
            raise RecoveryError("В папке нет data/analytics.sqlite3.")
        yield direct.resolve()
        return
    with tempfile.TemporaryDirectory(prefix="buh-import-") as directory:
        target = Path(directory) / "old.sqlite3"
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                files = [member for member in archive.infolist() if not member.is_dir()]
                name = candidate([member.filename for member in files])
                for suffix in ("", "-wal"):
                    matches = [member for member in files if member.filename == name + suffix]
                    if len(matches) > 1:
                        raise RecoveryError("Архив содержит дубликаты базы.")
                    if matches:
                        member = matches[0]
                        # Never follow archived symlinks or extract arbitrary paths.
                        if (member.external_attr >> 16) & 0o170000 == 0o120000:
                            raise RecoveryError("Ссылка вместо файла базы.")
                        copy_limited(archive.open(member), Path(str(target) + suffix), member.file_size)
        elif tarfile.is_tarfile(path):
            with tarfile.open(path, "r:*") as archive:
                files = [member for member in archive.getmembers() if member.isfile()]
                name = candidate([member.name for member in files])
                for suffix in ("", "-wal"):
                    matches = [member for member in files if member.name == name + suffix]
                    if len(matches) > 1:
                        raise RecoveryError("Архив содержит дубликаты базы.")
                    if matches:
                        member = matches[0]
                        copy_limited(archive.extractfile(member), Path(str(target) + suffix), member.size)
        else:
            raise RecoveryError("Нужен ZIP, TAR/TAR.GZ, папка бота или файл SQLite.")
        yield target


def checked_source(path):
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA query_only=ON")
        if connection.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise RecoveryError("Неподдерживаемая версия старой базы.")
        if connection.execute("PRAGMA quick_check").fetchall()[0][0] != "ok":
            raise RecoveryError("Старая база повреждена.")
        for table, columns in TABLES.items():
            entry = connection.execute(
                "SELECT type,sql FROM sqlite_master WHERE name=?", (table,)
            ).fetchone()
            if not entry or entry["type"] != "table" or not entry["sql"].upper().startswith("CREATE TABLE "):
                raise RecoveryError("Архив не содержит обычную базу buh.")
            actual = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
            if not set(columns) <= actual:
                raise RecoveryError("Структура старой базы не поддерживается.")
        days = {row[0] for row in connection.execute("SELECT day FROM daily_stats")}
        if not days:
            raise RecoveryError("В старой базе нет статистики.")
        for day in days:
            if date.fromisoformat(day).isoformat() != day:
                raise RecoveryError("Некорректная дата в старой базе.")
        for table in ("manual_expenses", "daily_overrides"):
            if any(row[0] not in days for row in connection.execute(f"SELECT day FROM {table}")):
                raise RecoveryError("Ручные расходы или корректировки не связаны с дневной статистикой.")
        return connection
    except BaseException:
        connection.close()
        raise


def read_rows(connection, table, columns):
    return connection.execute(f"SELECT {','.join(columns)} FROM {table}")


def merge(source, target):
    """Keep current API snapshots on overlapping dates, restore old manual entries once."""
    conn = target.conn
    added = expenses = overrides = 0
    affected = set()
    with conn:
        for old in read_rows(source, "daily_stats", DAILY):
            day = old["day"]
            affected.add(day)
            current = conn.execute("SELECT * FROM daily_stats WHERE day=?", (day,)).fetchone()
            if current is None:
                conn.execute(
                    f"INSERT INTO daily_stats({','.join(DAILY)}) VALUES ({','.join('?' for _ in DAILY)})",
                    tuple(old),
                )
                added += 1
            else:
                # Recover missing/unavailable source groups; a successful current refresh wins.
                for status, fields in (
                    ("playerok_status", ("revenue", "operation_count", "playerok_expense")),
                    ("holdboost_status", ("holdboost_expense", "holdboost_completed")),
                ):
                    if old[status] == "ok" and (
                        current[status] != "ok" or any(current[field] is None for field in fields)
                    ):
                        conn.execute(
                            f"UPDATE daily_stats SET {','.join(field+'=?' for field in fields)},"
                            f"{status}='ok' WHERE day=?", (*[old[field] for field in fields], day),
                        )
                if not current["notified_at"] and old["notified_at"]:
                    conn.execute("UPDATE daily_stats SET notified_at=? WHERE day=?", (old["notified_at"], day))
        for old in read_rows(source, "manual_expenses", EXPENSE):
            # IDs can collide after reinstall; deduplicate by original creation identity.
            key = tuple(old[field] for field in EXPENSE[:-1])
            current = conn.execute(
                "SELECT id,deleted_at FROM manual_expenses WHERE day=? AND category=? AND amount=? "
                "AND note=? AND created_at=? ORDER BY id LIMIT 1", key,
            ).fetchone()
            if current is None:
                conn.execute(
                    f"INSERT INTO manual_expenses({','.join(EXPENSE)}) VALUES (?,?,?,?,?,?)", tuple(old),
                )
                expenses += 1
            elif old["deleted_at"] and not current["deleted_at"]:
                conn.execute("UPDATE manual_expenses SET deleted_at=? WHERE id=?", (old["deleted_at"], current["id"]))
        for old in read_rows(source, "daily_overrides", OVERRIDE):
            if old["field"] not in OVERRIDE_FIELDS:
                raise RecoveryError("Неизвестный тип ручной корректировки.")
            result = conn.execute(
                "INSERT INTO daily_overrides(day,field,value,updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(day,field) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at "
                "WHERE excluded.updated_at > daily_overrides.updated_at", tuple(old),
            )
            overrides += result.rowcount
        for day in affected:
            target._recalculate(day)
    return added, expenses, overrides


def backup_and_merge(source, destination, backup_dir):
    if not destination.is_file() or destination.is_symlink():
        raise RecoveryError("Текущая база не найдена или является ссылкой.")
    if source.execute("SELECT COUNT(*) FROM daily_stats").fetchone()[0] == 0:
        raise RecoveryError("Старая база пуста.")
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(destination)) as live:
        if live.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise RecoveryError("Версия текущей базы не поддерживается.")
        fd, name = tempfile.mkstemp(prefix="before-import-", suffix=".sqlite3", dir=backup_dir)
        os.close(fd)
        backup = Path(name)
        with closing(sqlite3.connect(backup)) as saved:
            live.backup(saved)
            if saved.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RecoveryError("Не удалось создать корректную резервную копию.")
    target = Database(destination)
    try:
        counts = merge(source, target)
        first = target.first_day()
        last = target.conn.execute("SELECT MAX(day) FROM daily_stats").fetchone()[0]
    finally:
        target.close()
    return backup, counts, first, last


def run_import(path):
    import fcntl

    # Read only statistics from the archive, not .env, source or log files.
    path = path.resolve()
    os.chdir(BASE)
    destination = Settings().database_path.resolve()
    if not destination.is_relative_to((BASE / "data").resolve()):
        raise RecoveryError("Текущая база должна находиться внутри data.")
    with archive_database(path) as old:
        if old.resolve() == destination:
            raise RecoveryError("Нельзя импортировать текущую базу в саму себя.")
        with closing(checked_source(old)) as source, INSTALL_LOCK.open("a") as install_lock:
            fcntl.flock(install_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            active = subprocess.run(["systemctl", "is-active", "--quiet", SERVICE]).returncode == 0
            if active:
                subprocess.run(["systemctl", "stop", SERVICE], check=True)
            try:
                # Lock against any manually launched instance as well.
                from salesbot.main import process_lock

                with process_lock(destination):
                    backup, (days, expenses, overrides), first, last = backup_and_merge(
                        source, destination, BASE / ".updates" / "import-backups",
                    )
                print(f"Добавлено дней: {days}, расходов: {expenses}, корректировок: {overrides}.")
                print(f"Период в базе: {first} — {last}. Резервная копия: {backup}")
            finally:
                # Preserve the service account's ownership for lock/SQLite sidecars.
                if destination.is_file():
                    owner = destination.stat()
                    for suffix in ("-wal", "-shm", ".lock"):
                        sidecar = Path(str(destination) + suffix)
                        if sidecar.exists() and not sidecar.is_symlink():
                            os.chown(sidecar, owner.st_uid, owner.st_gid)
                if active:
                    subprocess.run(["systemctl", "start", SERVICE], check=True)
    print("Готово. В Telegram выберите «Статистика» → «Всё время».")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    if os.name != "posix" or os.geteuid() != 0:
        parser.error("Запустите импорт через sudo buh import.")
    try:
        run_import(args.archive)
    except RecoveryError as error:
        raise SystemExit(f"Импорт не завершён: {error}") from None
    except (OSError, sqlite3.Error, ValueError, RuntimeError, subprocess.SubprocessError, zipfile.BadZipFile,
            tarfile.TarError) as error:
        # Do not echo malformed archive content or any secret.
        raise SystemExit(f"Импорт не завершён: {type(error).__name__}. Проверьте архив и состояние сервиса.") from None


if __name__ == "__main__":
    main()
