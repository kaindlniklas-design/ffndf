#!/usr/bin/env python3
"""Consistent online SQLite backup; daily files, keep 30 days."""
import sqlite3,os,datetime
from pathlib import Path
basedir=Path(__file__).resolve().parent
db=Path(os.environ.get("FFNDF_DB", str(basedir/"data"/"ffndf.sqlite3")))
if not db.is_file():
    raise SystemExit("Keine Datenbank vorhanden – keine Sicherung erstellt.")
dest=basedir/"backups";dest.mkdir(mode=0o700,exist_ok=True)
target=dest/("ffndf-"+datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")+".sqlite3")
old_umask=os.umask(0o077)
try:
    with sqlite3.connect(f"file:{db}?mode=ro",uri=True) as src,sqlite3.connect(target) as dst:
        src.backup(dst)
        assert dst.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
    os.chmod(target,0o600)
    print("Sicherung:",target)
finally:os.umask(old_umask)
# keep all backups for 30 days; only this app's naming pattern
cutoff=datetime.datetime.now().timestamp()-30*86400
for f in dest.glob("ffndf-*.sqlite3"):
    if f!=target and f.is_file() and f.stat().st_mtime<cutoff:f.unlink()
