"""FFNDf updater. Root installs this file; it always runs as the app's Unix user."""
import datetime
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REPO = "https://github.com/kaindlniklas-design/ffndf.git"
FILES = ("app.py", "backup.py", "requirements.txt", "README.md", "VERSION", "RELEASE.json")
BUSY = {"queued", "preparing", "applying", "restarting"}


def version(v):
    if not isinstance(v, str) or not re.fullmatch(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}", v):
        raise ValueError("version")
    return tuple(map(int, v.split(".")))


def write_json(path, value):
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        os.chmod(tmp, 0o600)
        json.dump(value, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def copy_atomic(src, dst):
    tmp = dst.with_name(dst.name + ".update-tmp")
    shutil.copyfile(src, tmp)
    os.chmod(tmp, 0o600)
    with tmp.open("rb") as f:
        os.fsync(f.fileno())
    os.replace(tmp, dst)


class Update:
    def __init__(self, app):
        self.app = Path(app)
        self.data = self.app / "data"
        self.marker = self.data / "update-request.json"
        self.status_file = self.data / "update-status.json"
        self.work = self.data / "update-work"
        self.stage = self.work / "source"
        self.old = self.work / "old"
        self.transaction = self.work / "transaction.json"
        self.db = self.data / "ffndf.sqlite3"
        self.requested = json.loads(self.marker.read_text())["version"]
        version(self.requested)

    def status(self, phase, message):
        write_json(self.status_file, {"phase": phase, "message": message, "version": self.requested})

    def finish(self, phase, message):
        self.status(phase, message)
        # Disarm path unit before removing staging data; backups stay in backups/.
        self.marker.unlink(missing_ok=True)
        if self.work.exists():
            shutil.rmtree(self.work)

    def prepare(self):
        self.status("preparing", "Update wird heruntergeladen und geprüft …")
        if self.work.exists():
            if self.transaction.exists():
                raise RuntimeError("Interrupted transaction requires rollback")
            shutil.rmtree(self.work)
        self.work.mkdir(mode=0o700)
        subprocess.run(["git", "clone", "--depth", "1", "--single-branch", "--branch", "main", REPO, str(self.stage)],
                       check=True, timeout=120, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for f in FILES:
            p = self.stage / f
            if p.is_symlink() or not p.is_file() or p.stat().st_size > 5_000_000:
                raise ValueError("release file")
        staged_version = (self.stage / "VERSION").read_text().strip()
        manifest = json.loads((self.stage / "RELEASE.json").read_text())
        if staged_version != self.requested or manifest.get("version") != staged_version:
            raise ValueError("version changed")
        if version(staged_version) <= version((self.app / "VERSION").read_text().strip()):
            raise ValueError("not a newer version")
        # A changed dependency list requires manual installation; do not pip-install from the web.
        if (self.stage / "requirements.txt").read_bytes() != (self.app / "requirements.txt").read_bytes():
            raise ValueError("dependencies changed")
        for f in ("app.py", "backup.py"):
            code = (self.stage / f).read_text()
            compile(code, f, "exec")
            if f == "app.py" and not re.search(r'^APP_VERSION\s*=\s*["\']'+re.escape(staged_version)+r'["\']', code, re.M):
                raise ValueError("app/version mismatch")

    def apply(self):
        self.status("applying", "Datenbank und Programm werden gesichert …")
        self.old.mkdir(mode=0o700)
        for f in FILES:
            copy_atomic(self.app / f, self.old / f)
        # Called after ffndf.service has stopped; no web writes can race the backup.
        backup_dir = self.app / "backups"
        backup_dir.mkdir(mode=0o700, exist_ok=True)
        backup = backup_dir / ("ffndf-vor-update-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".sqlite3")
        with sqlite3.connect(f"file:{self.db}?mode=ro", uri=True) as a, sqlite3.connect(backup) as b:
            a.backup(b)
            if b.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("database backup")
        os.chmod(backup, 0o600)
        write_json(self.transaction, {"backup": str(backup)})
        self.status("applying", "Neue Programmversion wird installiert …")
        for f in FILES:
            copy_atomic(self.stage / f, self.app / f)
        self.status("restarting", "FFNDf wird neu gestartet …")

    def verify(self):
        for _ in range(35):
            try:
                with urllib.request.urlopen("http://127.0.0.1:8081/health", timeout=1) as response:
                    data = json.load(response)
                if data.get("ok") and data.get("version") == self.requested:
                    self.finish("success", "Version " + self.requested + " erfolgreich installiert.")
                    return
            except (OSError, ValueError):
                pass
            time.sleep(1)
        raise RuntimeError("health check")

    def rollback(self):
        if self.transaction.exists():
            info = json.loads(self.transaction.read_text())
            backup = Path(info["backup"])
            if backup.parent != self.app / "backups" or not backup.is_file():
                raise RuntimeError("missing backup")
            for f in FILES:
                copy_atomic(self.old / f, self.app / f)
            for ext in ("-wal", "-shm"):
                Path(str(self.db) + ext).unlink(missing_ok=True)
            copy_atomic(backup, self.db)
        # Keep marker until old service has been restarted by the root runner.
        self.status("restarting", "Vorherige Programmversion wird wiederhergestellt …")


def main():
    os.umask(0o077)
    if os.getuid() == 0:
        raise RuntimeError("must run as app user")
    app, action = sys.argv[1:]
    u = Update(app)
    if action == "recover":
        # Exit 10 signals an interrupted transaction. No data has been changed here.
        return 10 if u.transaction.exists() else 0
    if action == "prepare":
        u.prepare()
    elif action == "apply":
        u.apply()
    elif action == "verify":
        u.verify()
    elif action == "rollback":
        u.rollback()
    elif action == "failed_prepare":
        u.finish("error", "Update konnte nicht vorbereitet werden. GitHub, Version oder Abhängigkeiten prüfen; ggf. Termius verwenden.")
    elif action == "rolled_back":
        u.finish("rolled_back", "Update fehlgeschlagen. Vorherige Version und Datenbank wurden wiederhergestellt.")
    elif action == "failed_rollback":
        # Preserve rollback files and backup for manual recovery; avoid retry loops.
        u.status("error", "Automatische Wiederherstellung fehlgeschlagen. Bitte FFNDf-Dienst über Termius prüfen.")
        u.marker.unlink(missing_ok=True)
    else:
        raise ValueError("action")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        # Never log credentials, database rows or fetched content.
        print("FFNDf update phase failed.", file=sys.stderr)
        sys.exit(1)
