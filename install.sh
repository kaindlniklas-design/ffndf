#!/usr/bin/env bash
# Separate FFNDf service; does not change LagerPilot/Mein Zuhause.
set -euo pipefail
umask 077
if [[ $(id -u) == 0 ]]; then
    echo "Bitte als normaler Benutzer ausführen, nicht mit sudo."; exit 1
fi
SRC="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
APP="$HOME/ffndf-pi"
USER_NAME="$(id -un)"
PORT=8081
SERVICE="ffndf.service"
if ! [[ "$APP" =~ ^/[a-zA-Z0-9._/-]+$ ]]; then echo "Nicht unterstützter Installationspfad: $APP";exit 1;fi
if ! command -v systemctl >/dev/null; then echo "systemd fehlt.";exit 1;fi
# Do not install packages or change LagerPilot's environment. Pi has system Flask/waitress;
# if absent, user may install Debian packages or create an independent virtualenv.
PYTHON=/usr/bin/python3
if ! "$PYTHON" -c 'import flask, waitress' >/dev/null 2>&1; then
    echo "Flask oder Waitress fehlt im System-Python."
    echo "Bitte ggf. separat installieren: sudo apt install python3-flask python3-waitress"
    exit 1
fi
# Existing root-owned unit may initially have mode 0600. Read it with sudo;
# verify its service identity before treating occupied port 8081 as our own.
sudo -v
if ! command -v git >/dev/null || ! test -x /usr/sbin/runuser; then
    echo "Git oder runuser fehlt; bitte zuerst installieren."; exit 1
fi
# Never race an in-app update.
if [[ -f "$APP/data/update-request.json" ]]; then
    echo "Ein FFNDf-Update ist bereits angefordert. Bitte warten."; exit 1
fi
if sudo systemctl cat "$SERVICE" >/dev/null 2>&1; then
    unit_dir="$(sudo systemctl show "$SERVICE" --property=WorkingDirectory --value)"
    unit_user="$(sudo systemctl show "$SERVICE" --property=User --value)"
    if [[ "$unit_dir" != "$APP" || "$unit_user" != "$USER_NAME" ]]; then
        echo "Ein fremder Dienst namens $SERVICE existiert. Installation sicherheitshalber abgebrochen."
        exit 1
    fi
    echo "Bestehender FFNDf-Dienst erkannt – Update wird vorbereitet."
else
    if sudo test -e /etc/systemd/system/ffndf.service; then
        echo "FFNDf-Dienstdatei kann nicht gelesen werden; bitte systemd prüfen."
        exit 1
    fi
    if ! "$PYTHON" -c 'import socket; s=socket.socket();s.bind(("127.0.0.1",8081));s.close()'; then echo "Port 8081 ist durch einen anderen Dienst belegt; Installation abgebrochen.";exit 1;fi
fi
mkdir -p "$APP/data" "$APP/backups"
chmod 700 "$APP" "$APP/data" "$APP/backups"
if [[ -f "$APP/data/ffndf.sqlite3" ]]; then
    echo "Bestehende FFNDf-Datenbank wird gesichert."
    # Explicit SQLite online backup into existing installation before copying files.
    FFNDF_DB="$APP/data/ffndf.sqlite3" "$PYTHON" - "$APP" <<'PY'
import os,sqlite3,sys,datetime
from pathlib import Path
p=Path(sys.argv[1]); db=p/"data"/"ffndf.sqlite3"
dest=p/"backups"/("ffndf-vor-update-"+datetime.datetime.now().strftime("%Y%m%d-%H%M%S")+".sqlite3")
with sqlite3.connect(db) as a,sqlite3.connect(dest) as b:
    a.backup(b); assert b.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
print("Sicherung erstellt.")
PY
fi
if [[ "$SRC" != "$APP" ]]; then
    for f in app.py backup.py requirements.txt README.md VERSION RELEASE.json; do install -m 600 "$SRC/$f" "$APP/$f";done
fi
if [[ ! -e "$APP/.env" ]]; then
    CODE="$("$PYTHON" -c 'import secrets; print(secrets.token_urlsafe(24))')"
    printf 'REGISTRATION_CODE=%s\nFFNDF_DB=%s/data/ffndf.sqlite3\n' "$CODE" "$APP" > "$APP/.env"
    echo "Neuer Einrichtungscode erstellt. Sicher gespeichert unter $APP/.env."
fi
chmod 600 "$APP/.env"
sudo tee /etc/systemd/system/ffndf.service >/dev/null <<UNIT
[Unit]
Description=FF Niederndorf Sponsoring und Spenden
After=network.target

[Service]
Type=simple
User=$USER_NAME
WorkingDirectory=$APP
EnvironmentFile=$APP/.env
ExecStart=$PYTHON -m waitress --listen=127.0.0.1:$PORT --threads=2 app:app
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT
sudo tee /etc/systemd/system/ffndf-backup.service >/dev/null <<UNIT
[Unit]
Description=FF Niederndorf SQLite Sicherung

[Service]
Type=oneshot
User=$USER_NAME
WorkingDirectory=$APP
EnvironmentFile=$APP/.env
ExecStart=$PYTHON $APP/backup.py
UMask=0077
NoNewPrivileges=true
UNIT
sudo tee /etc/systemd/system/ffndf-backup.timer >/dev/null <<'UNIT'
[Unit]
Description=Tägliche FF Niederndorf Sicherung

[Timer]
OnCalendar=daily
Persistent=true
RandomizedDelaySec=15min

[Install]
WantedBy=timers.target
UNIT
# Root-owned updater code cannot be modified by the web process.
sudo install -d -o root -g root -m 755 /usr/local/lib/ffndf
sudo install -o root -g root -m 644 "$SRC/update_worker.py" /usr/local/lib/ffndf/update_worker.py
sudo install -o root -g root -m 755 "$SRC/update-runner.sh" /usr/local/lib/ffndf/update-runner.sh
sudo tee /etc/systemd/system/ffndf-update.service >/dev/null <<UNIT
[Unit]
Description=FFNDf kontrolliertes Update
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/lib/ffndf/update-runner.sh $USER_NAME $APP
TimeoutStartSec=480
UMask=0077
UNIT
sudo tee /etc/systemd/system/ffndf-update.path >/dev/null <<UNIT
[Unit]
Description=FFNDf Updateanforderung überwachen

[Path]
PathExists=$APP/data/update-request.json
Unit=ffndf-update.service

[Install]
WantedBy=multi-user.target
UNIT
sudo chmod 644 /etc/systemd/system/ffndf-update.service /etc/systemd/system/ffndf-update.path
# Clear stale status only after a manual install, never delete data or backups.
rm -f "$APP/data/update-status.json"
# Systemd unit files contain no passwords; credentials stay in the private .env.
sudo chmod 644 /etc/systemd/system/ffndf.service /etc/systemd/system/ffndf-backup.service /etc/systemd/system/ffndf-backup.timer
sudo systemctl daemon-reload
sudo systemctl enable ffndf.service ffndf-backup.timer ffndf-update.path
sudo systemctl restart ffndf.service
sudo systemctl start ffndf-backup.timer ffndf-update.path
for i in {1..20}; do
    if "$PYTHON" -c 'import urllib.request,json; d=json.load(urllib.request.urlopen("http://127.0.0.1:8081/health",timeout=1));assert d["ok"] and d["version"]=="2.4.0"' 2>/dev/null;then
        echo "FFNDf läuft auf 127.0.0.1:8081."
        echo "Für HTTPS: zuerst sudo tailscale serve status prüfen. Nur wenn 8443 frei ist:"
        echo "sudo tailscale serve --bg --https=8443 http://127.0.0.1:8081"
        echo "Anschließend Einrichtungscode lokal anzeigen: grep '^REGISTRATION_CODE=' $APP/.env"
        exit 0
    fi
    sleep 1
done
echo "Gesundheitsprüfung fehlgeschlagen: sudo journalctl -u ffndf.service -n 50 --no-pager"
exit 1
