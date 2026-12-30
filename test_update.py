"""Offline update simulation: no network or root actions, temporary DB only."""
import json
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch
import update_worker as w

with tempfile.TemporaryDirectory() as tmp:
    app=Path(tmp);(app/"data").mkdir();(app/"backups").mkdir()
    for f in w.FILES:
        (app/f).write_text('APP_VERSION = "2.3.8"\n' if f=="app.py" else
            "2.3.8\n" if f=="VERSION" else "{}" if f=="RELEASE.json" else "")
    db=app/"data"/"ffndf.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE sample (n INTEGER)");conn.execute("INSERT INTO sample VALUES (42)")
    marker=app/"data"/"update-request.json"
    marker.write_text(json.dumps({"version":"2.3.9"}))
    u=w.Update(app)
    def clone(*args,**kwargs):
        u.stage.mkdir()
        for f in w.FILES:
            (u.stage/f).write_text((app/f).read_text())
        (u.stage/"VERSION").write_text("2.3.9\n")
        (u.stage/"RELEASE.json").write_text('{"version":"2.3.9"}')
        (u.stage/"app.py").write_text('APP_VERSION = "2.3.9"\n')
    with patch.object(w.subprocess,"run",clone):u.prepare()
    u.apply()
    assert (app/"VERSION").read_text().strip()=="2.3.9"
    assert u.transaction.exists() and list((app/"backups").glob("*.sqlite3"))
    with sqlite3.connect(db) as conn:conn.execute("UPDATE sample SET n=99")
    u.rollback()
    assert (app/"VERSION").read_text().strip()=="2.3.8"
    with sqlite3.connect(db) as conn:assert conn.execute("SELECT n FROM sample").fetchone()[0]==42
    u.finish("rolled_back","Test")
    assert not marker.exists() and not u.work.exists()
    assert json.loads(u.status_file.read_text())["phase"]=="rolled_back"
    marker.write_text(json.dumps({"version":"2.3.9"}))
    u=w.Update(app)
    with patch.object(w.subprocess,"run",clone):u.prepare()
    u.apply()
    import io
    with patch.object(w.urllib.request,"urlopen",lambda *a,**k:io.BytesIO(b'{"ok":true,"version":"2.3.9"}')):
        u.verify()
    assert not marker.exists() and json.loads(u.status_file.read_text())["phase"]=="success"
    assert (app/"VERSION").read_text().strip()=="2.3.9"
print("OK: Staging, Versionsprüfung, SQLite-Sicherung, Anwendung, Rückkehr zur vorherigen Version und Erfolgsprüfung (offline simuliert).")
