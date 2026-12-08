"""Root systemd updater. Uses stdlib and a separate venv; preserves bot data and VPN state."""

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

BASE = Path("/opt/playerok-analytics")
UNITS = Path("/etc/systemd/system")
LIB = Path("/usr/local/lib/buh")
CLI = Path("/usr/local/bin/buh")
REPO = "https://github.com/vort1xxx/buh_bot.git"
SERVICE = "playerok-analytics.service"
PROTECTED = {
    ".git",
    ".env",
    ".venv",
    ".updates",
    ".reference",
    ".release",
    ".release-files",
    "data",
    "logs",
    "vpn",
    "bin",
}


def run(command, *, cwd=None, capture=False, check=True):
    result = subprocess.run(
        list(map(str, command)),
        cwd=cwd,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        timeout=1800,
    )
    if check and result.returncode:
        # Do not dump stderr from a config check, which might contain user input.
        raise RuntimeError(f"Команда завершилась с кодом {result.returncode}: {Path(str(command[0])).name}")
    return result


def atomic_text(path, content, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".new")
    temporary.write_text(content, encoding="utf-8")
    temporary.chmod(mode)
    temporary.replace(path)


def source_files(source):
    result = run(["git", "-C", source, "ls-files", "-z"], capture=True)
    files = []
    for value in result.stdout.split("\0"):
        if not value:
            continue
        relative = Path(value)
        if relative.is_absolute() or ".." in relative.parts or relative.parts[0] in PROTECTED:
            raise RuntimeError("Репозиторий содержит файл в защищённом каталоге установки.")
        if (source / relative).is_symlink():
            raise RuntimeError("Символические ссылки в обновлении не поддерживаются.")
        files.append(value)
    required = {
        "pyproject.toml",
        "salesbot/main.py",
        "deploy/update.py",
        "deploy/update-run.sh",
        "deploy/buh-update.service",
        "deploy/buh-update.timer",
        "deploy/buh",
    }
    if not required <= set(files):
        raise RuntimeError("Неполный репозиторий обновления.")
    return files


def record_release(source, base=BASE):
    revision = run(["git", "-C", source, "rev-parse", "HEAD"], capture=True).stdout.strip()
    files = source_files(source)
    atomic_text(base / ".release", revision + "\n")
    atomic_text(base / ".release-files", json.dumps(files, ensure_ascii=False))
    atomic_text(base / ".updates/base-python", str(Path(sys._base_executable).resolve()) + "\n")


class Updater:
    def __init__(self, base=BASE, units=UNITS, lib=LIB, cli=CLI):
        self.base, self.units, self.lib, self.cli = base, units, lib, cli
        self.work = base / ".updates"
        if base.is_symlink() or self.work.is_symlink():
            raise RuntimeError("Каталоги установки и обновлений не должны быть ссылками.")
        self.work.mkdir(mode=0o755, exist_ok=True)
        self.journal = self.work / "transaction.json"

    def path(self, relative):
        value = Path(relative)
        if value.is_absolute() or ".." in value.parts or value.parts[0] in PROTECTED:
            raise RuntimeError("Недопустимый путь файла обновления.")
        result = self.base / value
        if not result.resolve().is_relative_to(self.base.resolve()) or result.is_symlink():
            raise RuntimeError("Файл обновления выходит за пределы установки.")
        return result

    def active(self):
        return run(["systemctl", "is-active", "--quiet", SERVICE], check=False, capture=True).returncode == 0

    def managed(self):
        result = {
            self.units / name: self.base / "deploy" / name
            for name in (SERVICE, "buh-update.service", "buh-update.timer")
        }
        if (self.units / "buh-vpn.service").exists():
            result[self.units / "buh-vpn.service"] = self.base / "deploy/buh-vpn.service"
        result[self.lib / "update.py"] = self.base / "deploy/update.py"
        result[self.lib / "update-run.sh"] = self.base / "deploy/update-run.sh"
        result[self.cli] = self.base / "deploy/buh"
        return result

    def allowed_restore_path(self, target):
        return (
            target == self.base / ".release"
            or target == self.base / ".release-files"
            or target in self.managed()
            or (
                target.resolve().is_relative_to(self.base.resolve())
                and target.relative_to(self.base).parts[0] not in PROTECTED
            )
        )

    def save_journal(self, state):
        atomic_text(self.journal, json.dumps(state), 0o600)

    def backup_database(self, python, backup):
        code = "from salesbot.config import Settings; print(Settings().database_path.resolve())"
        path = Path(run([python, "-c", code], cwd=self.base, capture=True).stdout.strip())
        if not path.resolve().is_relative_to((self.base / "data").resolve()):
            raise RuntimeError("База должна находиться в каталоге data.")
        if not path.is_file():
            return None
        saved = backup / "database.sqlite3"
        with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(saved)) as target:
            version = source.execute("PRAGMA user_version").fetchone()[0]
            source.backup(target)
        saved.chmod(0o600)
        return {"path": str(path), "version": version}

    def prepare(self, source, revision):
        python = self.base / ".venv/bin/python"
        base_python = run(
            [python, "-c", "import sys; print(sys._base_executable)"], capture=True
        ).stdout.strip()
        candidate = self.work / f"venv-{revision}-{time.time_ns()}"
        try:
            run([base_python, "-m", "venv", candidate])
            binary = candidate / "bin/python"
            run([binary, "-m", "pip", "install", "--timeout", "30", "--retries", "2", source])
            code = (
                "from salesbot.config import Settings; "
                f"Settings(_env_file={str(self.base / '.env')!r}); "
                "from salesbot.playerok_assets import ensure_playerok_ca; ensure_playerok_ca(); "
                "from tls_requests.models.libraries import TLSLibrary; TLSLibrary.load()"
            )
            run([binary, "-c", code], cwd=source, capture=True)
        except BaseException:
            self.discard_venv(candidate)
            raise
        return candidate

    def discard_venv(self, path):
        if not path.exists():
            return
        if (
            path.is_symlink()
            or path.parent.resolve() != self.work.resolve()
            or not path.name.startswith("venv-")
        ):
            raise RuntimeError("Небезопасный путь временного окружения.")
        if path.resolve() == (self.base / ".venv").resolve():
            raise RuntimeError("Нельзя удалять действующее окружение.")
        shutil.rmtree(path)

    def switch_venv(self, candidate, previous, was_link):
        live = self.base / ".venv"
        if was_link:
            live.unlink()
        else:
            live.rename(previous)
        live.symlink_to(candidate, target_is_directory=True)

    def postflight(self):
        run(
            [
                "runuser",
                "-u",
                "salesbot",
                "--",
                self.base / ".venv/bin/python",
                "-m",
                "salesbot.main",
                "--check",
            ],
            cwd=self.base,
        )

    def restore(self, state):
        if state["active"]:
            run(["systemctl", "stop", SERVICE], check=False, capture=True)
        for saved in state["files"]:
            target = Path(saved["target"])
            if not self.allowed_restore_path(target):
                raise RuntimeError("Небезопасный путь в журнале отката.")
            if saved["backup"]:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(saved["backup"], target)
            elif target.is_file():
                target.unlink()
        live, previous = self.base / ".venv", Path(state["previous_venv"])
        if not previous.resolve().is_relative_to(self.work.resolve()):
            raise RuntimeError("Небезопасный путь окружения для отката.")
        if state["venv_was_link"]:
            if live.is_symlink():
                live.unlink()
            elif live.exists():
                raise RuntimeError("Нельзя заменить неожиданный каталог .venv при откате.")
            live.symlink_to(previous, target_is_directory=True)
        elif previous.exists():
            if live.is_symlink():
                live.unlink()
            elif live.exists():
                raise RuntimeError("Каталог .venv изменён во время обновления.")
            previous.rename(live)
        run(["systemctl", "daemon-reload"])
        database = state.get("database")
        if database and Path(database["path"]).exists():
            with closing(sqlite3.connect(database["path"])) as connection:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version != database["version"]:
                raise RuntimeError(
                    "Код восстановлен, но схема БД изменилась. Сервис остановлен; резервная копия в .updates/backups."
                )
        if state["active"]:
            run(["systemctl", "start", SERVICE])
        self.journal.unlink(missing_ok=True)
        if state.get("candidate"):
            self.discard_venv(Path(state["candidate"]))

    def recover(self):
        if self.journal.exists():
            print("[buh update] Восстанавливаю прерванное обновление.", flush=True)
            self.restore(json.loads(self.journal.read_text()))

    def apply(self, source, candidate, revision, files):
        previous_files = json.loads((self.base / ".release-files").read_text())
        backup = self.work / "backups" / str(time.time_ns())
        backup.mkdir(parents=True, mode=0o700)
        live = self.base / ".venv"
        was_link = live.is_symlink()
        previous_venv = live.resolve() if was_link else self.work / f"legacy-{time.time_ns()}"
        targets = {self.path(name) for name in set(previous_files) | set(files)}
        targets.update(self.managed())
        targets.update({self.base / ".release", self.base / ".release-files"})
        state = {
            "active": self.active(),
            "files": [],
            "previous_venv": str(previous_venv),
            "venv_was_link": was_link,
            "candidate": str(candidate),
        }
        for index, target in enumerate(sorted(targets)):
            saved = backup / str(index) if target.is_file() else None
            if saved:
                shutil.copy2(target, saved)
            state["files"].append({"target": str(target), "backup": str(saved) if saved else None})
        self.save_journal(state)
        try:
            if state["active"]:
                run(["systemctl", "stop", SERVICE])
            state["database"] = self.backup_database(live / "bin/python", backup)
            self.save_journal(state)
            for name in files:
                target = self.path(name)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source / name, target)
            for name in set(previous_files) - set(files):
                self.path(name).unlink(missing_ok=True)
            self.switch_venv(candidate, previous_venv, was_link)
            self.postflight()
            for target, incoming in self.managed().items():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(incoming, target)
                target.chmod(0o755 if target == self.cli or target.name == "update-run.sh" else 0o644)
            atomic_text(self.base / ".release", revision + "\n")
            atomic_text(self.base / ".release-files", json.dumps(files))
            run(["systemctl", "daemon-reload"])
            if state["active"]:
                run(["systemctl", "start", SERVICE])
                time.sleep(2)
                if not self.active():
                    raise RuntimeError("Бот не запустился после обновления.")
        except BaseException:
            print("[buh update] Обновление не прошло; восстанавливаю прежний код и окружение.", flush=True)
            self.restore(state)
            raise
        self.journal.unlink(missing_ok=True)
        self.prune({candidate.resolve(), previous_venv.resolve()})
        print(f"[buh update] Установлена версия {revision[:12]}.", flush=True)

    def prune(self, keep):
        for path in self.work.iterdir():
            if path.name.startswith(("venv-", "legacy-")) and path.resolve() not in keep:
                if path.is_symlink() or not path.resolve().is_relative_to(self.work.resolve()):
                    raise RuntimeError("Небезопасный путь старого окружения.")
                shutil.rmtree(path)
        backups = self.work / "backups"
        if backups.exists():
            for path in sorted(backups.iterdir(), key=lambda item: item.stat().st_mtime, reverse=True)[2:]:
                if path.is_symlink() or not path.resolve().is_relative_to(backups.resolve()):
                    raise RuntimeError("Небезопасный путь резервной копии.")
                shutil.rmtree(path)

    def update(self):
        self.recover()
        revision = run(["git", "ls-remote", "--heads", REPO, "main"], capture=True).stdout.split()[0]
        if (self.base / ".release").read_text().strip() == revision:
            print("[buh update] Уже установлена актуальная версия.", flush=True)
            return
        with tempfile.TemporaryDirectory(dir=self.work, prefix="source-") as temporary:
            source = Path(temporary) / "source"
            run(["git", "clone", "--depth", "1", "--branch", "main", REPO, source])
            revision = run(["git", "-C", source, "rev-parse", "HEAD"], capture=True).stdout.strip()
            files = source_files(source)
            print(
                f"[buh update] Готовлю {revision[:12]}; действующий бот пока продолжает работу.", flush=True
            )
            candidate = self.prepare(source, revision)
            self.apply(source, candidate, revision, files)


def main():
    parser = argparse.ArgumentParser(description="Automatic buh updater")
    parser.add_argument("--record", type=Path)
    args = parser.parse_args()
    if args.record:
        record_release(args.record)
        return
    if sys.platform != "linux" or os.geteuid() != 0:
        raise SystemExit("Обновление запускается от root на Linux через buh-update.service.")
    import fcntl

    with open("/run/lock/buh-install.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("[buh update] Другой установщик уже работает; проверка отложена.")
            return
        Updater().update()


if __name__ == "__main__":
    main()
