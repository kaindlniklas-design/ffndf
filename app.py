import base64
import binascii
import html
import csv
import io
import json
import os
import secrets
import shutil
import subprocess
import re
import urllib.request
import smtplib
import ssl
import fcntl
import zipfile
from email.message import EmailMessage
from email.headerregistry import Address
from urllib.parse import quote
from decimal import Decimal, InvalidOperation
from datetime import date, datetime, timedelta, timezone
from functools import wraps

import sqlite3
import hashlib
from pathlib import Path
from flask import Flask, Response, jsonify, request

app = Flask(__name__)
LOGO_MAX_BYTES = 10 * 1024 * 1024
JSON_MAX_BYTES = 1024 * 1024
app.config["MAX_CONTENT_LENGTH"] = LOGO_MAX_BYTES + JSON_MAX_BYTES
app.config["MAX_FORM_MEMORY_SIZE"] = JSON_MAX_BYTES
DB_PATH = Path(os.environ.get("FFNDF_DB", str(Path(__file__).parent / "data" / "ffndf.sqlite3"))).resolve()

APP_VERSION = "2.7.3"
MAIN_BENEFITS = ["Festplakat", "Titelseite des Festflyers"]
OLD_TAX_NOTE = "Für diese Leistung besteht keine Umsatzsteuerpflicht. Es wird keine Umsatzsteuer verrechnet."
DEFAULT_TAX_NOTE = ("Die Freiwillige Feuerwehr Niederndorf ist eine Körperschaft öffentlichen Rechts. "
                    "Die gegenständliche Leistung ist gemäß § 2 Abs. 3 UStG 1994 nicht umsatzsteuerbar. "
                    "Es wird daher keine Umsatzsteuer ausgewiesen.")
RELEASE_URL = "https://raw.githubusercontent.com/kaindlniklas-design/ffndf/main/RELEASE.json"
SESSION_DAYS = 30
PACKAGES = {"Bronze": 125.0, "Silber": 150.0, "Gold": 300.0}
PACKAGE_BENEFITS = {
    "Bronze": "Festflyer",
    "Silber": "Monitorwerbung\nFeuerwehrwebsite\nBauzaunbanner Dorfzentrum",
    "Gold": "Festflyer\nMonitorwerbung\nBauzaunbanner Dorfzentrum\nBauzaunbanner Festeingang\nSocial Media",
}
STATUSES = ["Noch nicht angefragt", "Angefragt", "Zugesagt", "Rechnung erstellt", "Rechnung versendet", "Bezahlt", "Abgeschlossen", "Abgesagt"]
CONFIRMED_STATUSES = ("Zugesagt", "Rechnung erstellt", "Rechnung versendet", "Bezahlt", "Abgeschlossen")


class DBcursor(sqlite3.Cursor):
    def __enter__(self):
        return self
    def __exit__(self, *args):
        self.close()


class DBconnection(sqlite3.Connection):
    def cursor(self):
        return super().cursor(factory=DBcursor)
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


sqlite3.register_adapter(Decimal, lambda d: str(d))
sqlite3.register_adapter(date, lambda d: d.isoformat())
sqlite3.register_adapter(datetime, lambda d: d.astimezone(timezone.utc).isoformat(sep=" ", timespec="seconds"))


def dict_row(cursor, row):
    return {col[0]: value for col, value in zip(cursor.description, row)}


def db_connect():
    DB_PATH.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=20, factory=DBconnection)
    conn.row_factory = dict_row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 20000")
    return conn


def normalize_status(value):
    aliases={"Noch nicht kontaktiert":"Noch nicht angefragt","Noch nicht gefragt":"Noch nicht angefragt","Gefragt":"Angefragt","Nachfassen":"Angefragt","Re geschrieben":"Rechnung erstellt","Gezahlt":"Bezahlt","Kein Sponsor":"Abgesagt"}
    return aliases.get(value,value) if isinstance(value,str) else value


def workflow_paid(row):
    amount=Decimal(str(row.get("amount") or 0))
    received=row.get("received_amount")
    if received is None:received=amount if row.get("paid") else 0
    return amount>0 and Decimal(str(received))+Decimal(str(row.get("natural_value") or 0))>=amount


def workflow_complete(row):
    agreed={x.strip() for x in (row.get("benefits") or "").splitlines() if x.strip()}
    try:
        completed=row.get("completed_benefits") or []
        if isinstance(completed,str):completed=json.loads(completed)
        return agreed.issubset({x for x in completed if isinstance(x,str)})
    except (ValueError,TypeError):
        return False


def workflow_status(row, *, package_confirmed=False, invoice_created=False, invoice_sent=False):
    """Derive status from facts after a meaningful action; never invent receipts."""
    st=normalize_status(row.get("status")) or STATUSES[0]
    if st=="Abgesagt" and not package_confirmed:
        return st
    if workflow_paid(row):
        return "Abgeschlossen" if workflow_complete(row) else "Bezahlt"
    if invoice_sent or row.get("invoice_sent_at") or st=="Rechnung versendet":
        return "Rechnung versendet"
    if invoice_created or row.get("invoice_number") or st=="Rechnung erstellt":
        return "Rechnung erstellt"
    if package_confirmed or st in CONFIRMED_STATUSES or (row.get("received_amount") or 0)>0:
        return "Zugesagt"
    return st if st in STATUSES else STATUSES[0]


def validate_manual_status(status,row):
    if status in ("Bezahlt","Abgeschlossen") and not workflow_paid(row):
        raise ValueError("Bitte zuerst den vollständigen Zahlungseingang erfassen.")
    if status=="Abgeschlossen" and not workflow_complete(row):
        raise ValueError("Bitte zuerst alle vereinbarten Werbeleistungen erledigen.")


def sponsor_workflow(data,row,old=None):
    """An explicit manual choice wins; otherwise advance only on relevant edits."""
    requested=normalize_status(data.get("status",old["status"] if old else STATUSES[0]))
    if requested not in STATUSES:
        raise ValueError("Ungültiger Status.")
    if "status_manual" in data and not isinstance(data["status_manual"],bool):
        raise ValueError("Ungültige Statusauswahl.")
    if "package_confirmed" in data and not isinstance(data["package_confirmed"],bool):
        raise ValueError("Ungültige Paketauswahl.")
    # Older clients may explicitly send a changed status without the new flag.
    manual=data.get("status_manual",False) or ("status_manual" not in data and "status" in data and requested not in ("Zugesagt","Bezahlt","Abgeschlossen") and (old is None or requested!=old["status"]))
    if manual:
        validate_manual_status(requested,row)
        return requested
    if old is not None and data.get("status_manual") is False:
        # The displayed status may be stale after a background mail/worklist action.
        # Only an explicit manual choice can overwrite it; meaningful actions derive it below.
        requested=old["status"]
    row={**row,"status":requested}
    confirmed=bool(row.get("package")) and (data.get("package_confirmed") is True or (old is None and bool(data.get("package"))) or (old is not None and row["package"]!=old["package"]))
    if old is not None and requested==old["status"] and not confirmed:
        # A contact/address edit must not undo an intentionally chosen status.
        before=sponsor_dict(old)
        if (row["amount"]==money(before["amount"]) and row["received_amount"]==money(before["received_amount"]) and
            money(row.get("natural_value") or 0)==money(old.get("natural_value") or 0) and row["benefits"]==old["benefits"] and json.loads(row["completed_benefits"])==sorted(before["completed_benefits"])):
            return requested
    if not row.get("package") and requested in ("Noch nicht angefragt","Angefragt","Zugesagt") and not row.get("invoice_number") and not row.get("received_amount"):
        return "Angefragt" if requested=="Angefragt" else STATUSES[0]
    return workflow_status(row,package_confirmed=confirmed)


def migrate_workflow(conn,columns):
    if "invoice_sent_at" in columns:
        return
    conn.execute("ALTER TABLE sponsors ADD COLUMN invoice_sent_at TEXT")
    conn.execute("ALTER TABLE sponsors ADD COLUMN follow_up_needed INTEGER NOT NULL DEFAULT 0")
    for row in conn.execute("SELECT * FROM sponsors").fetchall():
        old=row["status"]
        st=workflow_status({**row,"status":normalize_status(old)})
        # Legacy 'Nachfassen' remains visible as a separately editable reminder.
        conn.execute("UPDATE sponsors SET status=?,follow_up_needed=? WHERE id=?",(st,int(old=="Nachfassen"),row["id"]))


def init_db():
    with db_connect() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT, display_name TEXT NOT NULL, email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS login_attempts (email TEXT NOT NULL, attempted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE INDEX IF NOT EXISTS login_attempts_idx ON login_attempts(email, attempted_at);
        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, expires_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sponsors (
            id INTEGER PRIMARY KEY AUTOINCREMENT, year INTEGER NOT NULL, company TEXT NOT NULL,
            contact TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL DEFAULT '', email TEXT NOT NULL DEFAULT '',
            address TEXT NOT NULL DEFAULT '', package TEXT NOT NULL DEFAULT 'Bronze', amount NUMERIC NOT NULL DEFAULT 125,
            status TEXT NOT NULL DEFAULT 'Noch nicht angefragt', paid INTEGER NOT NULL DEFAULT 0,
            payment_date TEXT, invoice_number TEXT NOT NULL DEFAULT '', invoice_date TEXT, due_date TEXT,
            benefits TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_by TEXT NOT NULL DEFAULT '', received_amount NUMERIC, completed_benefits TEXT NOT NULL DEFAULT '[]', logo_received INTEGER NOT NULL DEFAULT 0, invoice_salutation TEXT NOT NULL DEFAULT '', address_addition TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS sponsors_year_idx ON sponsors(year);
        CREATE TABLE IF NOT EXISTS logo_assets (
            digest TEXT PRIMARY KEY, content BLOB NOT NULL, size INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sponsor_logos (
            sponsor_id INTEGER PRIMARY KEY REFERENCES sponsors(id) ON DELETE CASCADE,
            digest TEXT NOT NULL REFERENCES logo_assets(digest),
            filename TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS sponsor_logos_digest_idx ON sponsor_logos(digest);
        CREATE TABLE IF NOT EXISTS donations (
            id INTEGER PRIMARY KEY AUTOINCREMENT, year INTEGER NOT NULL, donor TEXT NOT NULL DEFAULT '',
            contact TEXT NOT NULL DEFAULT '', address TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT 'Geldspende',
            purpose TEXT NOT NULL DEFAULT '', amount NUMERIC NOT NULL DEFAULT 0, received_amount NUMERIC NOT NULL DEFAULT 0,
            received INTEGER NOT NULL DEFAULT 0, donation_date TEXT, method TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '',
            thanked INTEGER NOT NULL DEFAULT 0, cancelled INTEGER NOT NULL DEFAULT 0, notes TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_by TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS donations_year_idx ON donations(year);
        CREATE TABLE IF NOT EXISTS fest_years (
            year INTEGER PRIMARY KEY CHECK(year BETWEEN 2000 AND 2100),
            config TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS invoice_layout (
            id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS app_settings (
            id INTEGER PRIMARY KEY CHECK(id=1), organization TEXT NOT NULL DEFAULT 'Feuerwehr Niederndorf',
            event_name TEXT NOT NULL DEFAULT 'Jährliches Feuerwehrfest', address TEXT NOT NULL DEFAULT '',
            email TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL DEFAULT '', iban TEXT NOT NULL DEFAULT '',
            bic TEXT NOT NULL DEFAULT '', bank TEXT NOT NULL DEFAULT '', invoice_prefix TEXT NOT NULL DEFAULT '',
            tax_note TEXT NOT NULL DEFAULT '', default_due_days INTEGER NOT NULL DEFAULT 14,
            show_invoice_number INTEGER NOT NULL DEFAULT 0
        );
        """)
        if "active" not in {r["name"] for r in conn.execute("PRAGMA table_info(users)")}:
            conn.execute("ALTER TABLE users ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
        conn.execute("INSERT OR IGNORE INTO app_settings(id) VALUES (1)")
        settings_columns={r["name"] for r in conn.execute("PRAGMA table_info(app_settings)")}
        if "show_invoice_number" not in settings_columns:
            conn.execute("ALTER TABLE app_settings ADD COLUMN show_invoice_number INTEGER NOT NULL DEFAULT 0")
        for bank_field in ("raika_iban","raika_bic","raika_bank","raika_holder"):
            if bank_field not in settings_columns:
                conn.execute("ALTER TABLE app_settings ADD COLUMN "+bank_field+" TEXT NOT NULL DEFAULT ''")
        # Replace the previous built-in notice; preserve any individually edited note.
        conn.execute("UPDATE app_settings SET tax_note=? WHERE TRIM(tax_note) IN ('',?)",
                     (DEFAULT_TAX_NOTE,OLD_TAX_NOTE))
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(sponsors)")}
        if "received_amount" not in columns:
            conn.execute("ALTER TABLE sponsors ADD COLUMN received_amount NUMERIC")
        if "completed_benefits" not in columns:
            conn.execute("ALTER TABLE sponsors ADD COLUMN completed_benefits TEXT NOT NULL DEFAULT '[]'")
        if "logo_received" not in columns:
            conn.execute("ALTER TABLE sponsors ADD COLUMN logo_received INTEGER NOT NULL DEFAULT 0")
        if "invoice_salutation" not in columns:
            conn.execute("ALTER TABLE sponsors ADD COLUMN invoice_salutation TEXT NOT NULL DEFAULT ''")
        if "address_addition" not in columns:
            conn.execute("ALTER TABLE sponsors ADD COLUMN address_addition TEXT NOT NULL DEFAULT ''")
        if "salutation_mode" not in columns:
            conn.execute("ALTER TABLE sponsors ADD COLUMN salutation_mode TEXT NOT NULL DEFAULT 'du'")
        conn.execute("CREATE TABLE IF NOT EXISTS mail_settings (id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL)")
        migrate_workflow(conn,columns)
        # Additive migrations only; historical records are not reclassified.
        for key,definition in {
            "natural": "INTEGER NOT NULL DEFAULT 0", "natural_value":"NUMERIC NOT NULL DEFAULT 0",
            "natural_description":"TEXT NOT NULL DEFAULT ''", "main_sponsor":"INTEGER NOT NULL DEFAULT 0",
            "main_surcharge":"NUMERIC NOT NULL DEFAULT 0", "payment_method":"TEXT NOT NULL DEFAULT ''",
            "receipt_done":"INTEGER NOT NULL DEFAULT 0", "request_sent_at":"TEXT", "request_revision":"INTEGER",
            "early_invoice":"INTEGER NOT NULL DEFAULT 0","payment_note":"TEXT NOT NULL DEFAULT ''",
            "payment_exception":"INTEGER NOT NULL DEFAULT 0","logo_confirmed":"INTEGER NOT NULL DEFAULT 0",
            "first_name":"TEXT NOT NULL DEFAULT ''"
        }.items():
            if key not in columns: conn.execute("ALTER TABLE sponsors ADD COLUMN "+key+" "+definition)
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_main_sponsor ON sponsors(year) WHERE main_sponsor=1")
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS overview_revisions (
          year INTEGER NOT NULL, revision INTEGER NOT NULL, pdf BLOB NOT NULL,
          config TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          released INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(year,revision)
        );
        CREATE TABLE IF NOT EXISTS overview_state (year INTEGER PRIMARY KEY, locked INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS historical_overviews (
          year INTEGER PRIMARY KEY CHECK(year BETWEEN 2000 AND 2100), pdf BLOB NOT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS sponsor_plans (year INTEGER PRIMARY KEY, config TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sponsor_plan_mail (sponsor_id INTEGER NOT NULL REFERENCES sponsors(id) ON DELETE CASCADE,
            kind TEXT NOT NULL, state TEXT NOT NULL, stamped TEXT NOT NULL, PRIMARY KEY(sponsor_id,kind));
        CREATE TABLE IF NOT EXISTS overview_mail_log (
          id INTEGER PRIMARY KEY, sponsor_id INTEGER, year INTEGER, revision INTEGER, recipient TEXT, sent_at TEXT
        );
        CREATE TABLE IF NOT EXISTS invoice_archive (
          id INTEGER PRIMARY KEY, sponsor_id INTEGER NOT NULL, year INTEGER NOT NULL, filename TEXT NOT NULL,
          pdf BLOB NOT NULL, digest TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(sponsor_id,digest)
        );
        """)
        init_finance(conn)
        # Freeze the old defaults for each existing year; never modify agreed sponsorships.
        for row in conn.execute("SELECT year FROM sponsors UNION SELECT year FROM donations").fetchall():
            if 2000 <= row["year"] <= 2100:
                ensure_fest_year(conn, row["year"])


def hash_password(password):
    salt=secrets.token_hex(16)
    digest=hashlib.pbkdf2_hmac("sha256",password.encode(),bytes.fromhex(salt),600000).hex()
    return f"pbkdf2_sha256$600000${salt}${digest}"


def verify_password(password, encoded):
    try:
        algorithm, rounds, salt, digest=encoded.split("$")
        if algorithm!="pbkdf2_sha256" or int(rounds)!=600000:
            return False
        computed=hashlib.pbkdf2_hmac("sha256",password.encode(),bytes.fromhex(salt),int(rounds)).hex()
        return secrets.compare_digest(computed,digest)
    except (ValueError,TypeError):
        return False


def current_user():
    token = request.cookies.get("ffndf_session")
    if not token:
        return None
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT u.id,u.display_name,u.email,u.role
                   FROM sessions s JOIN users u ON u.id=s.user_id
                   WHERE s.id=? AND s.expires_at > CURRENT_TIMESTAMP AND u.active=1""",
                (token,),
            )
            return cur.fetchone()


READ_ONLY_ROLES = {"commander", "treasurer"}
READ_ONLY_ENDPOINTS = {"api_readonly_years", "api_readonly_sponsors", "api_change_password"}

def require_user(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user:
            return jsonify(error="Nicht angemeldet"), 401
        if user["role"] in READ_ONLY_ROLES and fn.__name__ not in READ_ONLY_ENDPOINTS:
            return jsonify(error="Dieser Zugang hat nur Leserechte für die Sponsoring-Auswertung."),403
        request.user = user
        return fn(*args, **kwargs)
    return wrapped


def sponsor_dict(row):
    d = dict(row)
    for key in ("payment_date", "invoice_date", "due_date"):
        if d.get(key):
            d[key] = str(d[key])
    if d.get("updated_at"):
        d["updated_at"] = str(d["updated_at"])
    d["amount"] = float(d.get("amount") or 0)
    d["paid"] = bool(d["paid"])
    for key in ("natural","main_sponsor","receipt_done","early_invoice","payment_exception","logo_confirmed"):
        d[key]=bool(d.get(key))
    for key in ("natural_value","main_surcharge"):
        d[key]=float(d.get(key) or 0)
    d["follow_up_needed"] = bool(d.get("follow_up_needed"))
    d["logo_received"] = bool(d.get("logo_received") or d.get("logo_name"))
    d["logo_name"] = d.get("logo_name") or ""
    d["logo_size"] = d.get("logo_size") or 0
    d["received_amount"] = float(d["received_amount"] if d.get("received_amount") is not None else (d["amount"] if d["paid"] else 0))
    try:
        items = json.loads(d.get("completed_benefits") or "[]")
        d["completed_benefits"] = [x for x in items if isinstance(x,str)] if isinstance(items,list) else []
    except (ValueError, TypeError):
        d["completed_benefits"] = []
    return d


def settings_dict(row):
    d=dict(row)
    d["show_invoice_number"]=bool(d.get("show_invoice_number"))
    d["tax_note"]=invoice_tax_note(d)
    d["invoice_pdf_available"]=invoice_pdf_available()
    d["invoice_preview_available"]=invoice_preview_available()
    return d


@app.before_request
def require_json():
    if request.path.startswith("/api/"):
        user=current_user()
        if user and user["role"] in READ_ONLY_ROLES:
            allowed = {("GET","/api/me"),("GET","/api/readonly/years"),("GET","/api/readonly/sponsors"),
                       ("POST","/api/logout"),("POST","/api/change-password")}
            if (request.method,request.path) not in allowed:
                return jsonify(error="Dieser Zugang hat nur Leserechte für die Sponsoring-Auswertung."),403
    if request.path.startswith("/api/") and request.method in ("POST","PUT","PATCH","DELETE") and update_status().get("phase") in UPDATE_BUSY_PHASES:
        return jsonify(error="Die App wird gerade aktualisiert. Bitte kurz warten."),503
    if request.path.startswith("/api/") and request.method in ("POST","PUT","PATCH"):
        upload = (request.mimetype == "multipart/form-data" and
                  ((request.method == "POST" and (request.path == "/api/sponsors" or re.fullmatch(r"/api/fest/[0-9]+/overview/upload",request.path))) or
                   (request.method == "PUT" and re.fullmatch(r"/api/sponsors/[0-9]+", request.path))))
        if upload:
            # Multipart is accepted only for explicitly allowed upload endpoints, with a non-simple header.
            if request.headers.get("X-FFNDF-Upload") != "1":
                return jsonify(error="Ungültige Upload-Anfrage."), 403
        elif not request.is_json:
            return jsonify(error="JSON erforderlich"), 415
        elif request.content_length is not None and request.content_length > (4*JSON_MAX_BYTES if re.fullmatch(r"/api/fest/[0-9]+",request.path) else JSON_MAX_BYTES):
            return jsonify(error="Anfrage zu groß."), 413


@app.errorhandler(413)
def too_large(_error):
    return jsonify(error="Datei oder Anfrage zu groß. Logos maximal 10 MB."), 413


@app.after_request
def no_cache(response):
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    # Only the authenticated invoice preview can be embedded, and only by this app.
    if re.fullmatch(r"/api/sponsors/[0-9]+/invoice",request.path):
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
    else:
        response.headers["X-Frame-Options"] = "DENY"
    return response


@app.get("/health")
def health():
    return jsonify(ok=True, service="FFNDf Sponsoring & Spenden", version=APP_VERSION)


@app.get("/api/me")
def api_me():
    return jsonify(user=current_user())


@app.post("/api/login")
def api_login():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).lower().strip()
    password = str(data.get("password", ""))
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM login_attempts WHERE attempted_at < datetime('now','-15 minutes')")
            cur.execute("SELECT count(*) AS n FROM login_attempts WHERE email=?", (email,))
            if cur.fetchone()["n"] >= 8:
                return jsonify(error="Zu viele Anmeldeversuche. Bitte in 15 Minuten erneut versuchen."), 429
            cur.execute("SELECT id,display_name,email,role,password_hash,active FROM users WHERE lower(email)=?", (email,))
            user = cur.fetchone()
            if not user or not user["active"] or len(password)>256 or not verify_password(password, user["password_hash"]):
                cur.execute("INSERT INTO login_attempts(email) VALUES (?)", (email,))
                return jsonify(error="E-Mail oder Passwort ist falsch"), 401
            cur.execute("DELETE FROM login_attempts WHERE email=?", (email,))
            token = secrets.token_urlsafe(32)
            expires = datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)
            cur.execute("DELETE FROM sessions WHERE expires_at <= CURRENT_TIMESTAMP")
            cur.execute("INSERT INTO sessions(id,user_id,expires_at) VALUES (?,?,?)", (token, user["id"], expires))
        conn.commit()
    resp = jsonify(user={k: user[k] for k in ("id", "display_name", "email", "role")})
    resp.set_cookie("ffndf_session", token, httponly=True, secure=True, samesite="Lax", max_age=SESSION_DAYS*86400)
    return resp


@app.post("/api/register")
def api_register():
    data = request.get_json(silent=True) or {}
    expected = os.environ.get("REGISTRATION_CODE", "")
    supplied = str(data.get("registration_code", ""))
    if not expected or not secrets.compare_digest(expected.encode(), supplied.encode()):
        return jsonify(error="Registrierung nur mit einem Einrichtungscode möglich."), 403
    email = str(data.get("email", "")).lower().strip()
    display_name = str(data.get("display_name", "")).strip()
    password = str(data.get("password", ""))
    if not email or "@" not in email or not display_name or not 12 <= len(password) <= 256:
        return jsonify(error="Bitte Name, gültige E-Mail und Passwort mit 12 bis 256 Zeichen angeben"), 400
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute("SELECT COUNT(*) AS c FROM users")
            count = cur.fetchone()["c"]
            if count != 0:
                return jsonify(error="Weitere Konten werden vom Administrator unter Einstellungen → Mitglieder angelegt."), 403
            cur.execute("SELECT id FROM users WHERE lower(email)=?", (email,))
            if cur.fetchone():
                return jsonify(error="Diese E-Mail ist bereits registriert"), 409
            role = "admin"
            pw_hash = hash_password(password)
            cur.execute(
                "INSERT INTO users(display_name,email,password_hash,role) VALUES (?,?,?,?)",
                (display_name, email, pw_hash, role),
            )
            user = dict(id=cur.lastrowid,display_name=display_name,email=email,role=role)
            cur.execute("DELETE FROM login_attempts WHERE email=?", (email,))
            token = secrets.token_urlsafe(32)
            expires = datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)
            cur.execute("INSERT INTO sessions(id,user_id,expires_at) VALUES (?,?,?)", (token, user["id"], expires))
        conn.commit()
    resp = jsonify(user=user)
    resp.set_cookie("ffndf_session", token, httponly=True, secure=True, samesite="Lax", max_age=SESSION_DAYS*86400)
    return resp


# Kommandant und Kassier haben ausschließlich Leserechte.
# Nur Administratoren verwalten Konten; bestehende Admins sind geschützt.
MEMBER_ROLES = {"user", "commander", "treasurer"}

def member_values(data, creating=False):
    if not isinstance(data, dict):
        raise ValueError("Ungültige Mitgliedsdaten.")
    name = data.get("display_name", "")
    email = data.get("email", "")
    role = data.get("role", "")
    password = data.get("password", "")
    if not isinstance(name,str) or not 1<=len(name.strip())<=120:
        raise ValueError("Bitte einen Namen eingeben (max. 120 Zeichen).")
    if not isinstance(email,str) or len(email)>254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",email.strip()):
        raise ValueError("Bitte eine gültige E-Mail-Adresse eingeben.")
    if not isinstance(role,str) or role not in MEMBER_ROLES:
        raise ValueError("Ungültige Mitgliedsrolle.")
    if not isinstance(password,str) or ((creating or password) and not 12<=len(password)<=256):
        raise ValueError("Das Passwort muss 12 bis 256 Zeichen haben.")
    active=data.get("active",True)
    if not isinstance(active,bool):
        raise ValueError("Ungültiger Kontostatus.")
    if creating and not active:
        raise ValueError("Neue Konten müssen aktiv sein.")
    return name.strip(),email.strip().lower(),role,password,active

@app.get("/api/members")
@require_user
def api_members_list():
    if request.user["role"]!="admin":return jsonify(error="Nur Administratoren."),403
    with db_connect() as conn:
        rows=conn.execute("SELECT id,display_name,email,role,active FROM users ORDER BY CASE WHEN role='admin' THEN 0 ELSE 1 END,display_name COLLATE NOCASE").fetchall()
    return jsonify(members=[dict(r,active=bool(r["active"])) for r in rows])

@app.post("/api/members")
@require_user
def api_members_create():
    if request.user["role"]!="admin":return jsonify(error="Nur Administratoren."),403
    try:name,email,role,password,active=member_values(request.get_json(silent=True),True)
    except ValueError as exc:return jsonify(error=str(exc)),400
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM users WHERE lower(email)=?",(email,)).fetchone():
            return jsonify(error="Diese E-Mail ist bereits registriert."),409
        cur=conn.execute("INSERT INTO users(display_name,email,role,password_hash,active) VALUES(?,?,?,?,1)",(name,email,role,hash_password(password)))
        return jsonify(ok=True,id=cur.lastrowid),201

@app.put("/api/members/<int:member_id>")
@require_user
def api_members_update(member_id):
    if request.user["role"]!="admin":return jsonify(error="Nur Administratoren."),403
    try:name,email,role,password,active=member_values(request.get_json(silent=True))
    except ValueError as exc:return jsonify(error=str(exc)),400
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row=conn.execute("SELECT id,email,role,active FROM users WHERE id=?",(member_id,)).fetchone()
        if not row:return jsonify(error="Mitglied nicht gefunden."),404
        if row["role"]=="admin":return jsonify(error="Administratorkonten sind geschützt."),403
        if conn.execute("SELECT 1 FROM users WHERE lower(email)=? AND id<>?",(email,member_id)).fetchone():
            return jsonify(error="Diese E-Mail ist bereits registriert."),409
        conn.execute("UPDATE users SET display_name=?,email=?,role=?,active=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",(name,email,role,int(active),member_id))
        if password:
            conn.execute("UPDATE users SET password_hash=? WHERE id=?",(hash_password(password),member_id))
            conn.execute("DELETE FROM login_attempts WHERE email=?",(email,))
        if password or not active or row["role"]!=role or row["email"]!=email:
            conn.execute("DELETE FROM sessions WHERE user_id=?",(member_id,))
        return jsonify(ok=True)


@app.post("/api/logout")
def api_logout():
    token = request.cookies.get("ffndf_session")
    if token:
        with db_connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM sessions WHERE id=?", (token,))
            conn.commit()
    resp = jsonify(ok=True)
    resp.delete_cookie("ffndf_session", secure=True, httponly=True, samesite="Lax")
    return resp


@app.post("/api/change-password")
@require_user
def api_change_password():
    data = request.get_json(silent=True) or {}
    current = str(data.get("current_password", ""))
    new = str(data.get("new_password", ""))
    if len(current)>256 or not 12 <= len(new) <= 256:
        return jsonify(error="Das neue Passwort muss 12 bis 256 Zeichen haben"), 400
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT password_hash FROM users WHERE id=?", (request.user["id"],))
            row = cur.fetchone()
            if not row or not verify_password(current, row["password_hash"]):
                return jsonify(error="Aktuelles Passwort ist falsch"), 400
            new_hash = hash_password(new)
            cur.execute("UPDATE users SET password_hash=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (new_hash, request.user["id"]))
            cur.execute("DELETE FROM sessions WHERE user_id=? AND id<>?", (request.user["id"],request.cookies.get("ffndf_session")))
        conn.commit()
    return jsonify(ok=True)


# Annual festival settings and package templates. Sponsor records keep their own
# snapshots of actual price and agreed benefits, independent of these templates.
FEST_TEXT_FIELDS = {
    "event_name": 160, "venue": 500, "contact": 500,
    "event_notes": 8000, "sponsoring_notes": 8000,
}
FEST_DATE_FIELDS = ("start_date", "end_date", "sponsor_deadline", "payment_due", "monitor_start_date")
FEST_TIME_FIELDS = ("start_time", "end_time")


def valid_year(value):
    if isinstance(value, bool):
        raise ValueError("Ungültiges Jahr.")
    try:
        year = int(value)
    except (ValueError, TypeError, OverflowError):
        raise ValueError("Ungültiges Jahr.")
    if not 2000 <= year <= 2100 or (isinstance(value, float) and not value.is_integer()):
        raise ValueError("Ungültiges Jahr.")
    return year


def default_fest(conn):
    row = conn.execute("SELECT event_name FROM app_settings WHERE id=1").fetchone()
    event_name = (row["event_name"] if row else "") or "Jährliches Feuerwehrfest"
    catalog = list(dict.fromkeys(line for lines in PACKAGE_BENEFITS.values() for line in lines.splitlines()))
    config = {key: "" for key in (*FEST_TEXT_FIELDS, *FEST_DATE_FIELDS, *FEST_TIME_FIELDS)}
    config.update(event_name=event_name, catalog=catalog,
                  packages={name: {"amount": amount, "benefits": PACKAGE_BENEFITS[name].splitlines()}
                            for name, amount in PACKAGES.items()})
    return config


# Only calendar context is shipped with the application; all financial figures
# and individual historical sponsor records stay in the local database.
HISTORICAL_YEARS = set(range(2016, 2027))
NO_FEST_YEARS = {2020: "Kein Fest – Corona", 2021: "Kein Fest – Corona"}

HISTORICAL_OFFERS = {
    2023: {"date":"2023-08-05","monitor_start":"2023-07-22","packages":[
        {"label":"Festflyer","amount":125,"benefits":["Festflyer"]},
        {"label":"Bauzaunbanner Festeingang","amount":25,"benefits":["Bauzaunbanner Festeingang"]},
        {"label":"Monitorwerbung","amount":125,"benefits":["Monitorwerbung"]}]},
    2024: {"date":"2024-08-03","monitor_start":"2024-07-20","packages":[
        {"label":"Analog","amount":125,"benefits":["Festflyer","Bauzaunbanner Dorfzentrum"]},
        {"label":"Digital","amount":125,"benefits":["Monitorwerbung"]},
        {"label":"Premium","amount":300,"benefits":["Festflyer","Bauzaunbanner Dorfzentrum","Monitorwerbung","Feuerwehrwebsite","Social Media","Bauzaunbanner Festeingang"]}]},
    2025: {"date":"2025-08-02","monitor_start":"2025-07-19","packages":[
        {"label":"Analog","amount":125,"benefits":["Festflyer","Bauzaunbanner Dorfzentrum"]},
        {"label":"Digital","amount":125,"benefits":["Monitorwerbung"]},
        {"label":"Premium","amount":300,"benefits":["Festflyer","Bauzaunbanner Dorfzentrum","Monitorwerbung","Feuerwehrwebsite","Social Media","Bauzaunbanner Festeingang"]}]},
}


def historical_fest(conn, year):
    cfg = default_fest(conn)
    offer = HISTORICAL_OFFERS.get(year)
    if not offer:
        return cfg
    cfg.update(event_name=f"Feuerwehrfest {year}", start_date=offer["date"], end_date=offer["date"],
               monitor_start_date=offer["monitor_start"], catalog=list(dict.fromkeys(
                   b for pkg in offer["packages"] for b in pkg["benefits"])),
               packages=dict(zip(PACKAGES, offer["packages"])))
    if year == 2023:
        cfg["main_surcharge"] = 0
    return cfg


def fest_config(conn, year):
    row = conn.execute("SELECT config FROM fest_years WHERE year=?", (year,)).fetchone()
    cfg=json.loads(row["config"]) if row else historical_fest(conn,year)
    cfg.setdefault("main_surcharge",200)
    cfg.setdefault("main_enabled",True)
    cfg.setdefault("descriptions",{})
    cfg.setdefault("illustrations",{})
    for k,v in cfg["packages"].items(): v.setdefault("label",k)
    return overview_defaults(cfg,year)


def ensure_fest_year(conn, year):
    if not conn.execute("SELECT 1 FROM fest_years WHERE year=?", (year,)).fetchone():
        conn.execute("INSERT OR IGNORE INTO fest_years(year,config) VALUES (?,?)",
                     (year, json.dumps(historical_fest(conn,year), ensure_ascii=False)))


def clean_fest_config(raw):
    if not isinstance(raw, dict):
        raise ValueError("Ungültige Festdaten.")
    result = {}
    for key, limit in FEST_TEXT_FIELDS.items():
        value = raw.get(key, "")
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError("Festangaben sind ungültig oder zu lang.")
        result[key] = value.strip()
    if not result["event_name"]:
        raise ValueError("Bitte einen Veranstaltungsnamen eingeben.")
    for key in FEST_DATE_FIELDS:
        value = raw.get(key, "")
        if not isinstance(value, str) or (value and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)):
            raise ValueError("Bitte gültige Datumsangaben eingeben.")
        if value:
            date.fromisoformat(value)
        result[key] = value
    for key in FEST_TIME_FIELDS:
        value = raw.get(key, "")
        if not isinstance(value, str) or (value and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value)):
            raise ValueError("Bitte gültige Uhrzeiten eingeben.")
        result[key] = value
    if result["start_date"] and result["end_date"] and result["end_date"] < result["start_date"]:
        raise ValueError("Das Festende darf nicht vor dem Festbeginn liegen.")
    if (result["end_date"] and result["end_date"] == result["start_date"]
            and result["start_time"] and result["end_time"] and result["end_time"] < result["start_time"]):
        raise ValueError("Bei einem Festende nach Mitternacht bitte das Enddatum des Folgetags eingeben.")
    catalog = raw.get("catalog")
    if not isinstance(catalog, list) or len(catalog) > 100:
        raise ValueError("Bitte höchstens 100 Werbeleistungen eintragen.")
    names = []
    for item in catalog:
        if not isinstance(item, str) or not item.strip() or len(item.strip()) > 180 or "\n" in item or "\r" in item:
            raise ValueError("Bitte jede Werbeleistung einzeln und mit maximal 180 Zeichen eintragen.")
        item = item.strip()
        if item.casefold() in {v.casefold() for v in names}:
            raise ValueError("Werbeleistungen dürfen nicht doppelt vorkommen.")
        names.append(item)
    result["catalog"] = names
    packages = raw.get("packages")
    if not isinstance(packages, dict) or set(packages) != set(PACKAGES):
        raise ValueError("Bitte die drei Sponsoring-Pakete vollständig einstellen.")
    result["main_surcharge"]=float(money(raw.get("main_surcharge",200)))
    result["main_enabled"]=raw.get("main_enabled",True) is True
    result["descriptions"]={}
    result["illustrations"]={}
    result["overview_headings"]={}
    for key,maxlen in (("descriptions",3000),("illustrations",450000),("overview_headings",180)):
        src=raw.get(key,{})
        if not isinstance(src,dict): raise ValueError("Ungültige Leistungsdetails.")
        for item,val in src.items():
            if item not in names: continue
            if not isinstance(val,str) or len(val)>maxlen: raise ValueError("Leistungsdetails zu lang.")
            result[key][item]=invoice_asset(val) if key=="illustrations" else val.strip()
    result["packages"] = {}
    for name in PACKAGES:
        pkg = packages[name]
        if not isinstance(pkg, dict):
            raise ValueError("Ungültiges Paket.")
        benefits = pkg.get("benefits")
        if not isinstance(benefits, list) or any(not isinstance(item, str) or item not in names for item in benefits):
            raise ValueError("Paketleistungen müssen im Leistungskatalog enthalten sein.")
        label=pkg.get("label",name)
        if not isinstance(label,str) or not label.strip() or len(label.strip())>70 or "\n" in label: raise ValueError("Ungültiger Paketname.")
        if label.strip().casefold() in {v["label"].casefold() for v in result["packages"].values()}: raise ValueError("Paketnamen müssen eindeutig sein.")
        result["packages"][name] = {
            "label":label.strip(),
            "amount": float(money(pkg.get("amount"))),
            "benefits": [item for item in names if item in benefits],
        }
    return overview_defaults(result)


@app.get("/api/fest/<int:year>")
@require_user
def api_fest_get(year):
    try:
        year = valid_year(year)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    with db_connect() as conn:
        return jsonify(year=year, config=fest_config(conn, year),
                       saved=bool(conn.execute("SELECT 1 FROM fest_years WHERE year=?", (year,)).fetchone()), overview=overview_info(conn,year))


@app.put("/api/fest/<int:year>")
@require_user
def api_fest_put(year):
    try:
        year = valid_year(year)
        data = clean_fest_config((request.get_json(silent=True) or {}).get("config"))
    except (ValueError, TypeError, AttributeError) as exc:
        return jsonify(error=str(exc)), 400
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if overview_info(conn,year)["locked"]:
            return jsonify(error="Die Sponsoringübersicht ist freigegeben. Zuerst eine neue Revision beginnen."),409
        if conn.execute("SELECT 1 FROM sponsor_plans WHERE year=?",(year,)).fetchone():
            try:clean_sponsor_plan(sponsor_plan(conn,year),data)
            except ValueError as exc:return jsonify(error=str(exc)),400
        conn.execute("""INSERT INTO fest_years(year,config) VALUES (?,?)
                        ON CONFLICT(year) DO UPDATE SET config=excluded.config,updated_at=CURRENT_TIMESTAMP""",
                     (year, json.dumps(data, ensure_ascii=False)))
        info=overview_info(conn,year)
    return jsonify(ok=True, year=year, config=data, saved=True, overview=info)


@app.get("/api/packages")
@require_user
def api_packages():
    try:
        year = valid_year(request.args.get("year", date.today().year))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    with db_connect() as conn:
        config = fest_config(conn, year)
    return jsonify(packages={name: val["amount"] for name, val in config["packages"].items()},
                   benefits={name: "\n".join(val["benefits"]) for name, val in config["packages"].items()},
                   catalog=config["catalog"], statuses=STATUSES)


@app.get("/api/years")
@require_user
def api_years():
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT year FROM sponsors UNION SELECT year FROM donations UNION SELECT year FROM fest_years UNION SELECT year FROM incident_bills ORDER BY year DESC")
            years = sorted(set(r["year"] for r in cur.fetchall()) | set(HISTORICAL_OFFERS) | HISTORICAL_YEARS,reverse=True)
    current = date.today().year
    if current not in years:
        years.insert(0, current)
    return jsonify(years=years)


# Keep uploaded art inside SQLite so that existing online backups include it.
# Content-addressed BLOBs can be reused across years without duplicating files.
SPONSOR_LIST_SQL = """SELECT s.*, l.filename AS logo_name, a.size AS logo_size
                      FROM sponsors s LEFT JOIN sponsor_logos l ON l.sponsor_id=s.id
                      LEFT JOIN logo_assets a ON a.digest=l.digest
                      WHERE s.year=? ORDER BY lower(s.company),s.id"""

def validate_logo(file):
    # Treat artwork as opaque downloadable data; never render SVG/PDF/PS inline.
    original = str(file.filename or "").replace("\\", "/").split("/")[-1]
    name = "".join(c for c in original if ord(c) >= 32 and ord(c) != 127).strip()
    if not name or len(name) > 180:
        raise ValueError("Bitte einen gültigen Dateinamen mit höchstens 180 Zeichen wählen.")
    ext = Path(name).suffix.lower()
    raw = file.read(LOGO_MAX_BYTES + 1)
    if not raw or len(raw) > LOGO_MAX_BYTES:
        raise ValueError("Logo muss vorhanden und maximal 10 MB groß sein.")
    checks = {
        ".png": raw.startswith(b"\x89PNG\r\n\x1a\n"),
        ".jpg": raw.startswith(b"\xff\xd8\xff"),
        ".jpeg": raw.startswith(b"\xff\xd8\xff"),
        ".webp": raw[:4] == b"RIFF" and raw[8:12] == b"WEBP",
        ".pdf": raw.startswith(b"%PDF-"),
        ".eps": raw.startswith(b"%!PS-Adobe"),
        ".svg": bool(re.search(rb"<svg(?:\s|>)", raw[:65536], re.IGNORECASE)),
        ".ai": raw.startswith((b"%PDF-", b"%!PS-Adobe")),
    }
    if not checks.get(ext, False):
        raise ValueError("Bitte ein gültiges Logo als PNG, JPG, WebP, PDF, SVG, EPS oder AI hochladen.")
    return name, hashlib.sha256(raw).hexdigest(), raw


def read_sponsor_input():
    logo = None
    if getattr(request, "mimetype", None) == "multipart/form-data":
        try:
            data = json.loads(request.form.get("payload", ""))
        except (ValueError, TypeError):
            raise ValueError("Ungültige Sponsordaten.")
        file = request.files.get("logo")
        if file is not None and file.filename:
            logo = validate_logo(file)
    else:
        data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        raise ValueError("Ungültige Sponsordaten.")
    if "address_addition" in data:
        value = data["address_addition"]
        if value is None:
            value = ""
        if not isinstance(value, str) or len(value.strip())>250 or "\n" in value or "\r" in value:
            raise ValueError("Adresszusatz muss eine einzelne Zeile mit höchstens 250 Zeichen sein.")
        data["address_addition"] = value.strip()
    if "salutation_mode" in data and data["salutation_mode"] not in ("du","sie"):
        raise ValueError("Bitte Du oder Sie auswählen.")
    for key in ("logo_received", "remove_logo", "follow_up_needed", "natural", "main_sponsor", "receipt_done", "early_invoice", "payment_exception", "logo_confirmed"):
        if key in data and not isinstance(data[key], bool):
            raise ValueError("Ungültiger Logo-Status.")
    for key,limit in (("first_name",100),("payment_note",1000)):
        if key in data:
            if not isinstance(data[key],str) or len(data[key])>limit:raise ValueError("Interne Sponsordaten ungültig.")
            data[key]=data[key].strip()
    return data, logo


def remove_unused_logos(conn):
    conn.execute("DELETE FROM logo_assets WHERE NOT EXISTS (SELECT 1 FROM sponsor_logos WHERE sponsor_logos.digest=logo_assets.digest)")


def update_sponsor_logo(conn, sponsor_id, data, logo):
    if logo:
        name, digest, raw = logo
        conn.execute("INSERT OR IGNORE INTO logo_assets(digest,content,size) VALUES (?,?,?)", (digest, raw, len(raw)))
        conn.execute("""INSERT INTO sponsor_logos(sponsor_id,digest,filename) VALUES (?,?,?)
                        ON CONFLICT(sponsor_id) DO UPDATE SET digest=excluded.digest,filename=excluded.filename""",
                     (sponsor_id, digest, name))
    elif data.get("remove_logo"):
        conn.execute("DELETE FROM sponsor_logos WHERE sponsor_id=?", (sponsor_id,))
    attached = conn.execute("SELECT 1 FROM sponsor_logos WHERE sponsor_id=?", (sponsor_id,)).fetchone()
    if attached:
        conn.execute("UPDATE sponsors SET logo_received=1 WHERE id=?", (sponsor_id,))
    elif "logo_received" in data or data.get("remove_logo"):
        conn.execute("UPDATE sponsors SET logo_received=? WHERE id=?", (int(data.get("logo_received", False)), sponsor_id))
    if logo or data.get("remove_logo"):
        remove_unused_logos(conn)


@app.get("/api/sponsors/<int:sponsor_id>/logo")
@require_user
def api_sponsor_logo(sponsor_id):
    with db_connect() as conn:
        row = conn.execute("""SELECT l.filename,a.content FROM sponsor_logos l
                              JOIN logo_assets a ON a.digest=l.digest WHERE l.sponsor_id=?""", (sponsor_id,)).fetchone()
    if not row:
        return jsonify(error="Keine Logodatei vorhanden."), 404
    # Always download as an attachment, including vector formats (no browser execution).
    filename = row["filename"]
    ext = Path(filename).suffix.lower()
    return Response(row["content"], mimetype="application/octet-stream",
                    headers={"Content-Disposition": "attachment; filename=\"logo"+ext+"\"; filename*=UTF-8''"+quote(filename, safe=""),
                             "Cache-Control":"no-store", "X-Content-Type-Options":"nosniff"})


@app.put("/api/sponsors/<int:sponsor_id>/benefit-completion")
@require_user
def api_benefit_completion(sponsor_id):
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict) or not isinstance(data.get("benefit"), str) or not isinstance(data.get("completed"), bool):
        return jsonify(error="Ungültige Werbeleistung."), 400
    try:
        year = valid_year(data.get("year"))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    benefit = data["benefit"]
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM sponsors WHERE id=? AND year=?", (sponsor_id, year)).fetchone()
        if not row:
            return jsonify(error="Sponsor nicht gefunden."), 404
        allowed = {line.strip() for line in row["benefits"].splitlines() if line.strip()}
        if benefit not in allowed or row["status"] == "Abgesagt":
            return jsonify(error="Diese Werbeleistung ist nicht (mehr) vereinbart."), 409
        done = set(x for x in sponsor_dict(row)["completed_benefits"] if isinstance(x,str) and x in allowed)
        if data["completed"] and benefit not in done and sponsorship_excluded(row,sponsor_plan(conn,year)):
            return jsonify(error="Zahlungsschluss verpasst. Bitte zuerst eine Ausnahme genehmigen."),409
        if data["completed"]:
            done.add(benefit)
        else:
            done.discard(benefit)
        items = sorted(done)
        status=workflow_status({**row,"completed_benefits":items}) if row["status"] in CONFIRMED_STATUSES else row["status"]
        conn.execute("""UPDATE sponsors SET completed_benefits=?,status=?,updated_at=CURRENT_TIMESTAMP,updated_by=?
                        WHERE id=?""", (json.dumps(items,ensure_ascii=False),status,request.user["display_name"],sponsor_id))
    return jsonify(ok=True,id=sponsor_id,year=year,completed_benefits=items,status=status)


def specialty(data,config,old=None):
    old=old or {}
    natural=data.get("natural",bool(old.get("natural")))
    main=data.get("main_sponsor",bool(old.get("main_sponsor")))
    method=data.get("payment_method",old.get("payment_method",""))
    if method not in ("","bar","ueberweisung"): raise ValueError("Ungültige Zahlungsart.")
    desc=str(data.get("natural_description",old.get("natural_description",""))).strip()[:2000]
    if main and not config.get("main_enabled",True) and not old.get("main_sponsor"):
        raise ValueError("Hauptsponsor ist für dieses Jahr nicht vorgesehen.")
    surcharge=money(old.get("main_surcharge") if old.get("main_sponsor") and main else config.get("main_surcharge",200)) if main else Decimal(0)
    return natural,main,method,desc,surcharge

def specialty_amount(data,config,package,amount,benefits,received,old=None):
    old=old or {}
    natural,main,method,desc,surcharge=specialty(data,config,old)
    if natural or main:
        package="Gold"
        if not (old.get("natural") or old.get("main_sponsor")) or old.get("package")!="Gold":
            amount=money(config["packages"]["Gold"]["amount"])+surcharge
        else:
            amount=money(old["amount"])-money(old.get("main_surcharge") or 0)+surcharge
        base=[x for x in benefits.splitlines() if x not in MAIN_BENEFITS]
        if not (old.get("natural") or old.get("main_sponsor")):
            base=list(dict.fromkeys(config["packages"]["Gold"]["benefits"]+base))
        benefits="\n".join(dict.fromkeys(base+ (MAIN_BENEFITS if main else [])))
    elif old.get("main_sponsor"):
        amount=money(old["amount"])-money(old.get("main_surcharge") or 0)
        benefits="\n".join(x for x in benefits.splitlines() if x not in MAIN_BENEFITS)
    natural_value=money(data.get("natural_value",old.get("natural_value") or config["packages"]["Gold"]["amount"])) if natural else Decimal(0)
    if natural and natural_value>amount: raise ValueError("Naturalvergütung darf den vereinbarten Betrag nicht übersteigen.")
    target=max(Decimal(0),amount-natural_value)
    if (method=="bar" and old.get("payment_method")!="bar") or (data.get("status_manual") and data.get("status")=="Bezahlt"):
        received=max(received,target,money(old.get("received_amount") or 0))
    done=bool(data.get("receipt_done",old.get("receipt_done"))) if method=="bar" else False
    if method=="bar" and (old.get("payment_method")!="bar" or received!=money(old.get("received_amount") or 0)): done=False
    return package,amount,benefits,received,{"natural":int(natural),"main_sponsor":int(main),"payment_method":method,"natural_description":desc if natural else "","main_surcharge":surcharge,"natural_value":natural_value,"receipt_done":int(done)}

def store_specialty(conn,sid,extra):
    conn.execute("UPDATE sponsors SET "+",".join(k+"=?" for k in extra)+" WHERE id=?",(*extra.values(),sid))

def main_available(conn,year,sid=None):
    return not conn.execute("SELECT 1 FROM sponsors WHERE year=? AND main_sponsor=1 AND id!=?",(year,sid or 0)).fetchone()


PLAN_FIELDS=("start","request","cutoff","close")
PLAN_MAIL=("request","followup","reminder1","reminder2")
def sponsor_plan(conn,year):
    row=conn.execute("SELECT config FROM sponsor_plans WHERE year=?",(year,)).fetchone()
    data=json.loads(row["config"]) if row else {}
    return {**{k:"" for k in PLAN_FIELDS},"reminder1":14,"reminder2":7,"events":[],"done_fixed":[],**data}

def plan_day(value):
    if not isinstance(value,str):raise ValueError("Ungültiges Datum.")
    if value and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}",value):raise ValueError("Ungültiges Datum.")
    if value:date.fromisoformat(value)
    return value

def clean_sponsor_plan(raw,fest):
    if not isinstance(raw,dict):raise ValueError("Ungültiger Zeitplan.")
    result={k:plan_day(raw.get(k,"")) for k in PLAN_FIELDS}
    for k in ("reminder1","reminder2"):
        v=raw.get(k,14 if k=="reminder1" else 7)
        if isinstance(v,bool) or not isinstance(v,int) or not 1<=v<=120:raise ValueError("Erinnerungen: 1–120 Tage vor Zahlungsschluss.")
        result[k]=v
    if result["reminder1"]<=result["reminder2"]:raise ValueError("Die erste Erinnerung muss vor der zweiten liegen.")
    seq=[result["start"],result["request"],fest.get("sponsor_deadline",""),result["cutoff"],result["close"],fest.get("start_date","")]
    dates=[d for d in seq if d]
    if dates!=sorted(dates):raise ValueError("Start, Anfragen, Zusagefrist, Zahlungsschluss, Abschluss und Fest müssen chronologisch sein.")
    if fest.get("start_date") and result["close"] and result["close"]>=fest["start_date"]:raise ValueError("Sponsoringabschluss muss vor dem Festbeginn liegen.")
    done=raw.get("done_fixed",[])
    if not isinstance(done,list):raise ValueError("Ungültiger Abschlussstatus.")
    result["done_fixed"]=[k for k in PLAN_FIELDS if k in done]
    result["events"]=[]
    events=raw.get("events",[])
    if not isinstance(events,list) or len(events)>300:raise ValueError("Maximal 300 Termine.")
    for item in events:
        if not isinstance(item,dict):raise ValueError("Ungültiger Termin.")
        title=item.get("title","");day=plan_day(item.get("date",""));benefit=item.get("benefit","");kind=item.get("kind","Sonstiges")
        if not isinstance(title,str) or not title.strip() or len(title)>180 or not day or not isinstance(benefit,str) or len(benefit)>180 or kind not in ("Bestellung","Druck","Start","Ende","Sonstiges"):raise ValueError("Terminbezeichnung, Art und Datum prüfen.")
        result["events"].append({"title":title.strip(),"date":day,"benefit":benefit,"kind":kind,"done":item.get("done") is True})
    return result

def store_plan_sponsor(conn,sid,data):
    for k in ("early_invoice","payment_exception","logo_confirmed","payment_note","first_name"):
        if k in data:conn.execute("UPDATE sponsors SET "+k+"=? WHERE id=?",(data[k],sid))

def sponsorship_excluded(row,plan,today=None):
    today=today or date.today().isoformat()
    cutoff=plan.get("cutoff")
    if not cutoff or today<=cutoff or row.get("payment_exception") or row.get("status") not in CONFIRMED_STATUSES:return False
    cash=max(Decimal(0),money(row.get("amount") or 0)-money(row.get("natural_value") or 0))
    if cash==0:return False
    received=money(row.get("received_amount") if row.get("received_amount") is not None else (cash if row.get("paid") else 0))
    return received<cash or not row.get("payment_date") or str(row["payment_date"])>cutoff

def plan_due(kind,plan,fest):
    if kind=="request":return plan.get("request","")
    if kind=="followup":return fest.get("sponsor_deadline","")
    cutoff=plan.get("cutoff")
    return (date.fromisoformat(cutoff)-timedelta(days=plan[kind])).isoformat() if cutoff else ""

def plan_mail_eligible(s,kind,plan,fest):
    due=plan_due(kind,plan,fest);today=date.today().isoformat()
    if not due or today<due or (plan.get("cutoff") and today>plan["cutoff"]):return False
    if kind=="request":return s["status"]=="Noch nicht angefragt" and not s.get("request_sent_at")
    if kind=="followup":return s["status"]=="Angefragt"
    return s["status"] in CONFIRMED_STATUSES and bool(s.get("invoice_sent_at")) and open_cash(s)>0 and today<=plan.get("cutoff","")

@app.get("/api/sponsor-plan/<int:year>")
@require_user
def api_sponsor_plan_get(year):
    try:year=valid_year(year)
    except ValueError as exc:return jsonify(error=str(exc)),400
    with db_connect() as conn:return jsonify(plan=sponsor_plan(conn,year))

@app.put("/api/sponsor-plan/<int:year>")
@require_user
def api_sponsor_plan_put(year):
    try:
        year=valid_year(year)
        with db_connect() as conn:
            data=clean_sponsor_plan((request.get_json(silent=True) or {}).get("plan"),fest_config(conn,year))
            conn.execute("INSERT INTO sponsor_plans(year,config) VALUES (?,?) ON CONFLICT(year) DO UPDATE SET config=excluded.config",(year,json.dumps(data,ensure_ascii=False)))
        return jsonify(plan=data)
    except (ValueError,TypeError,AttributeError) as exc:return jsonify(error=str(exc)),400

@app.post("/api/sponsor-plan/<int:year>/copy")
@require_user
def api_sponsor_plan_copy(year):
    try:
        year=valid_year(year);source=valid_year((request.get_json(silent=True) or {}).get("source"))
        if source==year:raise ValueError("Anderes Vorlagenjahr auswählen.")
        def shift(day):
            if not day:return ""
            d=date.fromisoformat(day);target=d.year+year-source
            try:return d.replace(year=target).isoformat()
            except ValueError:return d.replace(year=target,day=28).isoformat()
        with db_connect() as conn:
            plan=sponsor_plan(conn,source)
            for k in PLAN_FIELDS:plan[k]=shift(plan[k])
            for e in plan["events"]:e.update(date=shift(e["date"]),done=False)
            plan["done_fixed"]=[]
        return jsonify(plan=plan)
    except (ValueError,TypeError) as exc:return jsonify(error=str(exc)),400

@app.post("/api/sponsor-plan/<int:year>/du-default")
@require_user
def api_sponsor_du_default(year):
    if request.user["role"]!="admin":return jsonify(error="Nur Administratoren."),403
    if (request.get_json(silent=True) or {}).get("confirmed") is not True:return jsonify(error="Bitte bestätigen."),400
    with db_connect() as conn:
        count=conn.execute("UPDATE sponsors SET salutation_mode='du' WHERE year=? AND TRIM(contact)<>'' AND salutation_mode='sie'",(year,)).rowcount
    return jsonify(ok=True,count=count)


@app.get("/api/sponsors")
@require_user
def api_sponsors():
    year = int(request.args.get("year", date.today().year))
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(SPONSOR_LIST_SQL, (year,))
            rows = cur.fetchall()
        plan=sponsor_plan(conn,year)
        logs={}
        for log in conn.execute("SELECT m.sponsor_id,m.kind,m.state FROM sponsor_plan_mail m JOIN sponsors s ON s.id=m.sponsor_id WHERE s.year=?",(year,)).fetchall():
            logs.setdefault(log["sponsor_id"],{})[log["kind"]]=log["state"]
    return jsonify(sponsors=[{**sponsor_dict(r),"plan_excluded":sponsorship_excluded(r,plan),"plan_mail":logs.get(r["id"],{})} for r in rows])


@app.post("/api/sponsors")
@require_user
def api_sponsor_create():
    try:
        data, logo = read_sponsor_input()
    except (ValueError, TypeError) as exc:
        return jsonify(error=str(exc)), 400
    company = str(data.get("company", "")).strip()
    if not company:
        return jsonify(error="Firma ist erforderlich"), 400
    package = data.get("package", "")
    if package not in (*PACKAGES,""):
        return jsonify(error="Ungültiges Paket"), 400
    try:
        year = valid_year(data.get("year", date.today().year))
        with db_connect() as conn:
            config = fest_config(conn, year)
        template = config["packages"].get(package,{"amount":0,"benefits":[]})
        benefits = str(data.get("benefits", "\n".join(template["benefits"])))
        amount = money(data.get("amount", template["amount"]))
        received = money(data.get("received_amount", amount if data.get("paid") else 0))
        package,amount,benefits,received,extra=specialty_amount(data,config,package,amount,benefits,received)
        completed = benefit_checklist(data, benefits)
        wf={"package":package,"amount":amount,"received_amount":received,"benefits":benefits,"completed_benefits":completed}
        status=sponsor_workflow(data,{**wf,**extra})
        if "due_date" not in data:
            data["due_date"] = config["payment_due"]
        for k in ("payment_date","due_date"):
            if data.get(k):
                date.fromisoformat(data[k])
    except (ValueError,TypeError) as exc:
        return jsonify(error=str(exc)), 400
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if extra["main_sponsor"] and not main_available(conn,year): return jsonify(error="Für dieses Festjahr ist bereits ein Hauptsponsor ausgewählt."),409
        ensure_fest_year(conn, year)
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO sponsors(year,company,contact,phone,email,address,package,amount,status,paid,payment_date,due_date,benefits,notes,updated_by,received_amount,completed_benefits)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    year, company, str(data.get("contact", "")),
                    str(data.get("phone", "")), str(data.get("email", "")), str(data.get("address", "")),
                    package, amount, status,
                    received + extra["natural_value"] >= amount and amount > 0, data.get("payment_date") or (date.today() if received else None), data.get("due_date") or None,
                    benefits, str(data.get("notes", "")), request.user["display_name"], received, completed,
                ),
            )
            sid = cur.lastrowid
            store_specialty(conn,sid,extra)
            conn.execute("UPDATE sponsors SET invoice_salutation=?,address_addition=?,salutation_mode=? WHERE id=?", (str(data.get("invoice_salutation") or "").strip()[:250],data.get("address_addition",""),data.get("salutation_mode","du"),sid))
            conn.execute("UPDATE sponsors SET follow_up_needed=?,invoice_sent_at=? WHERE id=?",(int(data.get("follow_up_needed",False)),datetime.now(timezone.utc).isoformat() if status=="Rechnung versendet" else None,sid))
            update_sponsor_logo(conn, sid, data, logo)
            store_plan_sponsor(conn,sid,data)
        conn.commit()
    return jsonify(ok=True, id=sid)


@app.put("/api/sponsors/<int:sponsor_id>")
@require_user
def api_sponsor_update(sponsor_id):
    try:
        data, logo = read_sponsor_input()
    except (ValueError, TypeError) as exc:
        return jsonify(error=str(exc)), 400
    company = str(data.get("company", "")).strip()
    if not company:
        return jsonify(error="Firma ist erforderlich"), 400
    package = data.get("package", "")
    if package not in (*PACKAGES,""):
        return jsonify(error="Ungültiges Paket"), 400
    try:
        year = valid_year(data.get("year", date.today().year))
        with db_connect() as conn:
            old = conn.execute("SELECT * FROM sponsors WHERE id=?", (sponsor_id,)).fetchone()
            if not old:
                return jsonify(error="Sponsor nicht gefunden"), 404
            config=fest_config(conn,year)
            template = config["packages"].get(package,{"amount":0,"benefits":[]})
        same_package = old["package"] == package and old["year"] == year
        benefits = str(data.get("benefits", old["benefits"] if same_package else "\n".join(template["benefits"])))
        amount = money(data.get("amount", old["amount"] if same_package else template["amount"]))
        received = money(data.get("received_amount", amount if data.get("paid") else 0))
        package,amount,benefits,received,extra=specialty_amount(data,config,package,amount,benefits,received,old)
        completed = benefit_checklist(data, benefits)
        wf={"package":package,"amount":amount,"received_amount":received,"benefits":benefits,"completed_benefits":completed,**extra}
        status=sponsor_workflow(data,{**old,**wf},old)
        for k in ("payment_date","due_date"):
            if data.get(k):
                date.fromisoformat(data[k])
    except (ValueError,TypeError) as exc:
        return jsonify(error=str(exc)), 400
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if sponsorship_excluded({**old,**wf,"status":status,"payment_exception":data.get("payment_exception",old.get("payment_exception")),"payment_date":data.get("payment_date") or (str(date.today()) if received else None)},sponsor_plan(conn,year)) and set(json.loads(completed))-set(sponsor_dict(old)["completed_benefits"]):
            return jsonify(error="Zahlungsschluss verpasst. Bitte zuerst eine Ausnahme genehmigen."),409
        if extra["main_sponsor"] and not main_available(conn,year,sponsor_id): return jsonify(error="Für dieses Festjahr ist bereits ein Hauptsponsor ausgewählt."),409
        ensure_fest_year(conn, year)
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE sponsors SET year=?,company=?,contact=?,phone=?,email=?,address=?,package=?,amount=?,
                   status=?,paid=?,payment_date=?,due_date=?,benefits=?,notes=?,updated_at=CURRENT_TIMESTAMP,updated_by=?,received_amount=?,completed_benefits=? WHERE id=?""",
                (
                    year, company, str(data.get("contact", "")),
                    str(data.get("phone", "")), str(data.get("email", "")), str(data.get("address", "")),
                    package, amount, status,
                    received + extra["natural_value"] >= amount and amount > 0, data.get("payment_date") or (date.today() if received else None), data.get("due_date") or None,
                    benefits, str(data.get("notes", "")), request.user["display_name"], received, completed, sponsor_id,
                ),
            )
            if cur.rowcount != 1:
                return jsonify(error="Sponsor nicht gefunden"), 404
            store_specialty(conn,sponsor_id,extra)
            if "invoice_salutation" in data:
                conn.execute("UPDATE sponsors SET invoice_salutation=? WHERE id=?", (str(data.get("invoice_salutation") or "").strip()[:250],sponsor_id))
            if "salutation_mode" in data:
                conn.execute("UPDATE sponsors SET salutation_mode=? WHERE id=?", (data["salutation_mode"],sponsor_id))
            if "address_addition" in data:
                conn.execute("UPDATE sponsors SET address_addition=? WHERE id=?", (data["address_addition"],sponsor_id))
            if "follow_up_needed" in data:
                conn.execute("UPDATE sponsors SET follow_up_needed=? WHERE id=?",(int(data["follow_up_needed"]),sponsor_id))
            if status=="Rechnung versendet" and not old.get("invoice_sent_at"):
                conn.execute("UPDATE sponsors SET invoice_sent_at=? WHERE id=?",(datetime.now(timezone.utc).isoformat(),sponsor_id))
            update_sponsor_logo(conn, sponsor_id, data, logo)
            store_plan_sponsor(conn,sponsor_id,data)
        conn.commit()
    return jsonify(ok=True)


@app.delete("/api/sponsors/<int:sponsor_id>")
@require_user
def api_sponsor_delete(sponsor_id):
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT invoice_number,received_amount,paid FROM sponsors WHERE id=?", (sponsor_id,))
            record=cur.fetchone()
            if not record:
                return jsonify(error="Sponsor nicht gefunden"), 404
            if record["invoice_number"] or record["paid"] or (record["received_amount"] or 0)>0:
                return jsonify(error="Einträge mit Rechnungen oder Zahlungen können nicht gelöscht werden."), 409
            cur.execute("DELETE FROM sponsors WHERE id=?", (sponsor_id,))
            remove_unused_logos(conn)
        conn.commit()
    return jsonify(ok=True)


@app.post("/api/sponsors/<int:sponsor_id>/invoice-number")
@require_user
def api_invoice_number(sponsor_id):
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute("SELECT * FROM sponsors WHERE id=?", (sponsor_id,))
            sponsor = cur.fetchone()
            if not sponsor:
                return jsonify(error="Sponsor nicht gefunden"), 404
            if sponsor["invoice_number"]:
                return jsonify(invoice_number=sponsor["invoice_number"], invoice_date=str(sponsor["invoice_date"]) if sponsor["invoice_date"] else "")
            if sponsor["status"]=="Abgesagt" or not sponsor["package"]:
                return jsonify(error="Bitte zuerst ein Sponsoring-Paket verbindlich vereinbaren."),409
            cur.execute("SELECT invoice_prefix,default_due_days FROM app_settings WHERE id=1")
            settings=cur.fetchone()
            prefix = settings["invoice_prefix"] or str(sponsor["year"])
            cur.execute("SELECT invoice_number FROM sponsors WHERE invoice_number LIKE ?", (prefix + "-%",))
            max_no = 0
            for row in cur.fetchall():
                try:
                    max_no = max(max_no, int(str(row["invoice_number"]).split("-")[-1]))
                except Exception:
                    pass
            number = f"{prefix}-{max_no+1:03d}"
            invoice_date = date.today()
            cur.execute(
                "UPDATE sponsors SET invoice_number=?,invoice_date=?,due_date=COALESCE(due_date,?),status=?,updated_at=CURRENT_TIMESTAMP,updated_by=? WHERE id=?",
                (number, invoice_date, invoice_date+timedelta(days=settings["default_due_days"]),workflow_status(sponsor,invoice_created=True),request.user["display_name"], sponsor_id),
            )
        conn.commit()
    return jsonify(invoice_number=number, invoice_date=invoice_date.isoformat())


@app.get("/api/dashboard")
@require_user
def api_dashboard():
    year = int(request.args.get("year", date.today().year))
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT COUNT(*) AS sponsors,
                   COALESCE(SUM(CASE WHEN status IN ('Zugesagt','Rechnung erstellt','Rechnung versendet','Bezahlt','Abgeschlossen') THEN amount-natural_value ELSE 0 END),0) AS pledged,
                   COALESCE(SUM(COALESCE(received_amount, CASE WHEN paid THEN amount ELSE 0 END)),0) AS paid,
                   COALESCE(SUM(CASE WHEN status IN ('Zugesagt','Rechnung erstellt','Rechnung versendet','Bezahlt','Abgeschlossen') THEN MAX(0,amount-natural_value-COALESCE(received_amount, CASE WHEN paid THEN amount ELSE 0 END)) ELSE 0 END),0) AS open
                   FROM sponsors WHERE year=?""",
                (year,),
            )
            d = cur.fetchone()
            cur.execute("SELECT status,COUNT(*) AS c FROM sponsors WHERE year=? GROUP BY status", (year,))
            by_status = {r["status"]: r["c"] for r in cur.fetchall()}
    return jsonify(sponsors=d["sponsors"], pledged=round(float(d["pledged"]),2), paid=round(float(d["paid"]),2), open=round(float(d["open"]),2), by_status=by_status)


@app.get("/api/reports/years")
@require_user
def api_reports_years():
    """Live annual totals; no sample figures, no cross-year duplication."""
    return jsonify(years=annual_report_rows())

def annual_report_rows(read_only=False):
    with db_connect() as conn:
        year_sql = "SELECT year FROM sponsors UNION SELECT year FROM donations UNION SELECT year FROM fest_years"
        if not read_only: year_sql += " UNION SELECT year FROM incident_bills"
        years = {r["year"] for r in conn.execute(year_sql)}
        years |= set(HISTORICAL_OFFERS) | HISTORICAL_YEARS | {date.today().year}
        archives={r["year"] for r in conn.execute("SELECT year FROM historical_overviews")}
        years |= archives
        rows=[]
        for year in sorted(years):
            sp=conn.execute("""SELECT COUNT(*) AS entries,
                COALESCE(SUM(CASE WHEN status IN ('Zugesagt','Rechnung erstellt','Rechnung versendet','Bezahlt','Abgeschlossen') THEN 1 ELSE 0 END),0) AS confirmed,
                COALESCE(SUM(CASE WHEN status='Abgesagt' THEN 1 ELSE 0 END),0) AS declined,
                COALESCE(SUM(CASE WHEN natural THEN 1 ELSE 0 END),0) AS natural_count,
                COALESCE(SUM(CASE WHEN status IN ('Zugesagt','Rechnung erstellt','Rechnung versendet','Bezahlt','Abgeschlossen') THEN MAX(0,amount-natural_value) ELSE 0 END),0) AS pledged,
                COALESCE(SUM(COALESCE(received_amount,CASE WHEN paid THEN MAX(0,amount-natural_value) ELSE 0 END)),0) AS paid,
                COALESCE(SUM(CASE WHEN status IN ('Zugesagt','Rechnung erstellt','Rechnung versendet','Bezahlt','Abgeschlossen') THEN MAX(0,amount-natural_value-COALESCE(received_amount,CASE WHEN paid THEN MAX(0,amount-natural_value) ELSE 0 END)) ELSE 0 END),0) AS open,
                COALESCE(SUM(natural_value),0) AS natural_value FROM sponsors WHERE year=?""",(year,)).fetchone()
            dn=conn.execute("""SELECT COUNT(*) AS entries,
                COALESCE(SUM(CASE WHEN kind='Geldspende' AND NOT cancelled THEN received_amount ELSE 0 END),0) AS paid,
                COALESCE(SUM(CASE WHEN kind='Geldspende' AND NOT cancelled THEN MAX(0,amount-received_amount) ELSE 0 END),0) AS open
                FROM donations WHERE year=?""",(year,)).fetchone()
            inc={"entries":0,"paid":0,"open":0} if read_only else conn.execute("""SELECT COUNT(*) AS entries,
                COALESCE(SUM(CASE WHEN invoice_number IS NOT NULL AND invoice_number!='' THEN received ELSE 0 END),0) AS paid,
                COALESCE(SUM(CASE WHEN invoice_number IS NOT NULL AND invoice_number!='' THEN MAX(0,total-received) ELSE 0 END),0) AS open FROM incident_bills WHERE year=?""",(year,)).fetchone()
            cfg=fest_config(conn,year)
            has_sponsoring_data=bool(sp["entries"]+dn["entries"])
            has_data=bool(has_sponsoring_data or inc["entries"])
            event_note=NO_FEST_YEARS.get(year,"")
            rows.append(dict(year=year,has_data=has_data,has_sponsoring_data=has_sponsoring_data,
                no_fest=year in NO_FEST_YEARS,event_note=event_note,
                data_status="available" if has_data else "no_fest" if event_note else "missing",
                sponsoring_open=round(sp["open"]+dn["open"],2),
                sponsors=sp["confirmed"],sponsor_entries=sp["entries"],declined=sp["declined"],natural_count=sp["natural_count"],
                natural_value=round(sp["natural_value"],2),sponsoring=round(sp["paid"],2),sponsoring_pledged=round(sp["pledged"],2),
                donations=round(dn["paid"],2),incidents=round(inc["paid"],2),total=round(sp["paid"]+dn["paid"]+inc["paid"],2),
                open=round(sp["open"]+dn["open"]+inc["open"],2),historical_pdf=year in archives,
                fest_date="" if event_note else cfg.get("start_date") or HISTORICAL_OFFERS.get(year,{}).get("date","")))
    return rows

@app.get("/api/readonly/years")
@require_user
def api_readonly_years():
    # An explicit projection prevents document metadata and non-sponsoring
    # finance data (including incident-only years) leaking to viewers.
    fields=("year","has_sponsoring_data","no_fest","event_note","sponsoring","donations",
            "sponsoring_pledged","sponsoring_open","natural_value","sponsors")
    return jsonify(years=[{k:r[k] for k in fields} for r in annual_report_rows(read_only=True)])

@app.get("/api/readonly/sponsors")
@require_user
def api_readonly_sponsors():
    try: year=valid_year(request.args.get("year",date.today().year))
    except ValueError as exc: return jsonify(error=str(exc)),400
    with db_connect() as conn:
        cfg=fest_config(conn,year)
        rows=conn.execute("""SELECT company,package,amount,natural_value,main_sponsor,
            COALESCE(received_amount,CASE WHEN paid THEN MAX(0,amount-natural_value) ELSE 0 END) AS received
            FROM sponsors WHERE year=? AND
            (status IN ('Zugesagt','Rechnung erstellt','Rechnung versendet','Bezahlt','Abgeschlossen')
             OR COALESCE(received_amount,0)>0)
            ORDER BY company COLLATE NOCASE""",(year,)).fetchall()
        result=[]
        for r in rows:
            package=cfg["packages"].get(r["package"],{}).get("label",r["package"] or "Individuell")
            if r["main_sponsor"]: package+=" · Hauptsponsor"
            result.append(dict(company=r["company"],package=package,
                amount=round(max(0,float(r["amount"] or 0)-float(r["natural_value"] or 0)),2),
                received=round(float(r["received"] or 0),2),natural_value=round(float(r["natural_value"] or 0),2)))
    return jsonify(sponsors=result)

@app.get("/api/fest/<int:year>/historical-overview.pdf")
@require_user
def api_historical_overview(year):
    with db_connect() as conn:
        row=conn.execute("SELECT pdf FROM historical_overviews WHERE year=?",(year,)).fetchone()
    if not row:
        return jsonify(error="Historische Sponsoringübersicht nicht vorhanden."),404
    return pdf_response(row["pdf"],f"Sponsoringübersicht FFNDF {year} – Archiv.pdf")


def release_version(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}", value):
        raise ValueError("Ungültige Versionsnummer")
    return tuple(int(part) for part in value.split("."))


def clean_manifest(raw):
    if not isinstance(raw,dict):
        raise ValueError("Ungültige Versionsdaten")
    version=raw.get("version")
    release_version(version)
    history=[]
    entries=raw.get("history",[])
    if not isinstance(entries,list):
        raise ValueError("Ungültige Versionshistorie")
    for item in entries[:50]:
        if not isinstance(item,dict):
            continue
        release_version(item.get("version"))
        changes=item.get("changes",[])
        if not isinstance(changes,list):
            continue
        history.append({"version":item["version"],"date":str(item.get("date",""))[:20],"changes":[str(c)[:300] for c in changes[:20]]})
    return {"version":version,"released_at":str(raw.get("released_at",""))[:20],"history":history}


UPDATE_BUSY_PHASES={"queued","preparing","applying","restarting"}
UPDATE_DATA=Path(__file__).resolve().parent/"data"


def update_status():
    try:
        data=json.loads((UPDATE_DATA/"update-status.json").read_text())
        if isinstance(data,dict):
            return {k:data.get(k) for k in ("phase","message","version")}
    except (OSError,ValueError):
        pass
    return {}


def update_install_enabled():
    return (DB_PATH==UPDATE_DATA/"ffndf.sqlite3" and Path("/usr/local/lib/ffndf/update_worker.py").is_file()
            and Path("/etc/systemd/system/ffndf-update.path").is_file())


def update_write_json(path,value):
    temp=path.with_name(path.name+"."+secrets.token_hex(8))
    try:
        with open(temp,"x",encoding="utf-8") as file:
            os.chmod(temp,0o600)
            json.dump(value,file,ensure_ascii=False)
            file.flush();os.fsync(file.fileno())
        os.replace(temp,path)
    finally:
        temp.unlink(missing_ok=True)


@app.post("/api/system/install")
@require_user
def api_system_install():
    if request.user["role"]!="admin":
        return jsonify(error="Nur Administratoren können Updates installieren."),403
    if not update_install_enabled():
        return jsonify(error="Einmalige Einrichtung über Termius erforderlich."),409
    try:
        version=(request.get_json(silent=True) or {}).get("version")
        if release_version(version)<=release_version(APP_VERSION):raise ValueError()
    except (ValueError,TypeError,AttributeError):
        return jsonify(error="Bitte zuerst eine neuere Version suchen."),400
    with open(UPDATE_DATA/"update-lock","a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        marker=UPDATE_DATA/"update-request.json"
        if marker.exists() or update_status().get("phase") in UPDATE_BUSY_PHASES:
            return jsonify(error="Ein Update läuft bereits."),409
        update_write_json(UPDATE_DATA/"update-status.json",{"phase":"queued","message":"Update angefordert. Bitte warten …","version":version})
        try:
            update_write_json(marker,{"version":version})
        except OSError:
            update_write_json(UPDATE_DATA/"update-status.json",{"phase":"error","message":"Update konnte nicht angefordert werden.","version":version})
            return jsonify(error="Update konnte nicht angefordert werden."),500
    return jsonify(ok=True),202


@app.get("/api/system")
@require_user
def api_system():
    try:
        local=clean_manifest(json.loads((Path(__file__).parent/"RELEASE.json").read_text()))
    except (OSError,ValueError,TypeError):
        local={"version":APP_VERSION,"history":[],"released_at":""}
    result={"update_install_enabled":update_install_enabled(),"update_job":update_status(),"installed":APP_VERSION,"history":local["history"],"latest":None,"update_available":None,"check_error":None}
    if request.args.get("check")=="1":
        try:
            req=urllib.request.Request(RELEASE_URL+"?v="+str(int(datetime.now(timezone.utc).timestamp())), headers={"User-Agent":"FFNDf-Updatepruefung/2.0","Cache-Control":"no-cache"})
            with urllib.request.urlopen(req,timeout=5) as response:
                raw=response.read(65537)
            if len(raw)>65536:
                raise ValueError("Versionsdatei zu groß")
            remote=clean_manifest(json.loads(raw))
            result.update(latest=remote["version"],update_available=release_version(remote["version"])>release_version(APP_VERSION),history=remote["history"])
        except (OSError,ValueError,TypeError):
            result["check_error"]="GitHub derzeit nicht erreichbar oder Versionsdatei fehlt."
    return jsonify(**result)


# Invoice layout and artwork stay in the local database, never in the code repository.
INVOICE_LAYOUT_DEFAULTS = {
    "commander_title": "KOMMANDANT", "commander_name": "", "commander_phone": "",
    "commander_email": "", "editor_name": "", "place": "Niederndorf", "website": "",
    "account_holder": "", "payment_reference": "Unterstützung {year}",
    "use_signature": False, "logo": "", "signature": "", "background_pdf": "",
}
INVOICE_ORG_FIELDS = ("organization","address","email","phone","iban","bic")
INVOICE_IMAGE_LIMIT = 300 * 1024


def get_invoice_layout(conn):
    row = conn.execute("SELECT config FROM invoice_layout WHERE id=1").fetchone()
    return {**INVOICE_LAYOUT_DEFAULTS, **(json.loads(row["config"]) if row else {})}


def invoice_asset(value):
    if not isinstance(value, str):
        raise ValueError("Ungültige Bilddatei.")
    if not value:
        return ""
    match = re.fullmatch(r"data:image/(jpeg|png);base64,([A-Za-z0-9+/=]+)", value)
    if not match or len(match[2]) > (INVOICE_IMAGE_LIMIT+2)//3*4:
        raise ValueError("Bitte JPG oder PNG mit höchstens 300 KB auswählen.")
    try:
        raw = base64.b64decode(match[2], validate=True)
    except (ValueError,binascii.Error):
        raise ValueError("Ungültige Bilddatei.")
    if len(raw)>INVOICE_IMAGE_LIMIT or not (raw.startswith(b"\xff\xd8\xff") if match[1]=="jpeg" else raw.startswith(b"\x89PNG\r\n\x1a\n")):
        raise ValueError("Ungültige Bilddatei (JPG/PNG, maximal 300 KB).")
    return "data:image/"+match[1]+";base64,"+base64.b64encode(raw).decode("ascii")


# Prepared A4 letterheads contain only static artwork and private template settings.
# The resulting invoice is merged onto a new document; no PDF metadata/actions
# from the template are carried into an invoice.
INVOICE_PDF_LIMIT = 1024 * 1024

def invoice_background_available():
    try:
        from pypdf import PdfReader, PdfWriter
        return invoice_pdf_available()
    except ImportError:
        return False

def invoice_background(value):
    if not isinstance(value,str):
        raise ValueError("Ungültige PDF-Vorlage.")
    if not value:
        return "",None
    if not invoice_background_available():
        raise ValueError("Für PDF-Vorlagen bitte python3-pypdf und python3-reportlab installieren.")
    match=re.fullmatch(r"data:application/pdf;base64,([A-Za-z0-9+/=]+)",value)
    if not match or len(match[1])>(INVOICE_PDF_LIMIT+2)//3*4:
        raise ValueError("Bitte die vorbereitete A4-PDF-Vorlage (maximal 1 MB) auswählen.")
    try:
        from pypdf import PdfReader
        raw=base64.b64decode(match[1],validate=True)
        if len(raw)>INVOICE_PDF_LIMIT or not raw.startswith(b"%PDF-"):
            raise ValueError()
        reader=PdfReader(io.BytesIO(raw))
        if reader.is_encrypted or len(reader.pages)!=1:
            raise ValueError()
        page=reader.pages[0]
        if abs(float(page.mediabox.width)-595.28)>2 or abs(float(page.mediabox.height)-841.89)>2 or page.rotation!=0 or page.get("/Annots"):
            raise ValueError()
        if abs(float(page.mediabox.left))>.1 or abs(float(page.mediabox.bottom))>.1:
            raise ValueError()
        data=json.loads(str((reader.metadata or {}).get("/FFNDfTemplate","")))
        if data.get("format")!="FFNDF_INVOICE_LAYOUT_V1" or not isinstance(data.get("layout"),dict) or not isinstance(data.get("organization"),dict):
            raise ValueError()
        if data["layout"].get("background_pdf"):
            raise ValueError()
    except Exception:
        raise ValueError("Keine gültige vorbereitete FFNDf-A4-PDF-Vorlage. Bitte die leere Vorlagendatei verwenden.")
    return "data:application/pdf;base64,"+base64.b64encode(raw).decode("ascii"),data

def merge_invoice_background(overlay,background,subject,author):
    from pypdf import PdfReader,PdfWriter
    source=PdfReader(io.BytesIO(base64.b64decode(background.split(",",1)[1])))
    ink=PdfReader(io.BytesIO(overlay))
    writer=PdfWriter()
    page=writer.add_page(source.pages[0])
    page.merge_page(ink.pages[0],over=True)
    writer.add_metadata({"/Title":subject,"/Author":author})
    out=io.BytesIO();writer.write(out)
    return out.getvalue()


@app.post("/api/invoice-layout/preview-pdf")
@require_user
def api_invoice_layout_preview_pdf():
    if request.user["role"]!="admin":
        return jsonify(error="Nur Administratoren können die Rechnungsvorlage bearbeiten."),403
    payload=request.get_json(silent=True) or {}
    try:
        value,data=invoice_background(payload.get("background_pdf"))
        if not data:
            raise ValueError("Bitte eine PDF auswählen.")
        layout=clean_invoice_layout(data["layout"],INVOICE_LAYOUT_DEFAULTS)
        layout["background_pdf"]=value
        if not layout["signature"] or not layout["use_signature"]:
            raise ValueError("Die vorbereitete PDF benötigt die freigegebene Unterschriftsgrafik für längere Rechnungen.")
        org={}
        for key in INVOICE_ORG_FIELDS:
            v=data["organization"].get(key,"")
            if not isinstance(v,str) or len(v)>1000:
                raise ValueError("Ungültige Absenderangaben.")
            org[key]=v.strip()
        if not org["organization"]:
            raise ValueError("Bitte den Namen der Feuerwehr eingeben.")
    except (ValueError,TypeError,AttributeError) as exc:
        return jsonify(error=str(exc)),400
    return invoice_layout_response(layout,org)


def clean_invoice_layout(raw, old):
    if not isinstance(raw,dict):
        raise ValueError("Ungültige Rechnungsvorlage.")
    result = {}
    for key, default in INVOICE_LAYOUT_DEFAULTS.items():
        value = raw.get(key,old.get(key,default))
        if key == "background_pdf":
            result[key],background_data=invoice_background(value)
        elif key in ("logo","signature"):
            result[key] = invoice_asset(value)
        elif key == "use_signature":
            if not isinstance(value,bool):
                raise ValueError("Ungültige Unterschrift-Einstellung.")
            result[key] = value
        else:
            if not isinstance(value,str) or len(value)>500:
                raise ValueError("Rechnungsangaben sind zu lang oder ungültig.")
            result[key] = value.strip()
    if not result["signature"]:
        result["use_signature"] = False
    if result["background_pdf"]:
        # Static parts are embedded in the PDF. Retain the matching artwork and
        # contact details for the overflow layout and prevent inconsistent edits.
        fixed=clean_invoice_layout(background_data["layout"],INVOICE_LAYOUT_DEFAULTS)
        for key in ("commander_title","commander_name","commander_phone","commander_email","editor_name","website","logo","signature","use_signature"):
            if result[key]!=fixed[key]:
                raise ValueError("Feste Bestandteile der PDF können nicht geändert werden. Bitte zuerst die PDF-Vorlage entfernen.")
        if not result["use_signature"]:
            raise ValueError("Die PDF-Vorlage enthält eine feste Unterschrift. Bitte zuerst die PDF-Vorlage entfernen.")
    return result


def invoice_layout_response(layout, org):
    # For previews, only authenticated users see the saved artwork; sent with no-store.
    return jsonify(layout=layout,organization={key:org.get(key,"") for key in INVOICE_ORG_FIELDS})


@app.get("/api/invoice-layout")
@require_user
def api_invoice_layout_get():
    if request.user["role"]!="admin":
        return jsonify(error="Nur Administratoren können die Rechnungsvorlage bearbeiten."),403
    with db_connect() as conn:
        return invoice_layout_response(get_invoice_layout(conn),conn.execute("SELECT * FROM app_settings WHERE id=1").fetchone())


@app.put("/api/invoice-layout")
@require_user
def api_invoice_layout_put():
    if request.user["role"]!="admin":
        return jsonify(error="Nur Administratoren können die Rechnungsvorlage bearbeiten."),403
    payload=request.get_json(silent=True) or {}
    if not isinstance(payload,dict):
        return jsonify(error="Ungültige Rechnungsvorlage."),400
    with db_connect() as conn:
        try:
            layout=clean_invoice_layout(payload.get("layout"),get_invoice_layout(conn))
            org=conn.execute("SELECT * FROM app_settings WHERE id=1").fetchone()
            organization=payload.get("organization",{})
            if not isinstance(organization,dict):
                raise ValueError("Ungültige Absenderangaben.")
            for key in INVOICE_ORG_FIELDS:
                if key in organization:
                    value=organization[key]
                    if not isinstance(value,str) or len(value)>1000:
                        raise ValueError("Ungültige Absenderangaben.")
                    org[key]=value.strip()
            if org.get("raika_iban") and normalized_iban(org["iban"])==normalized_iban(org["raika_iban"]):
                raise ValueError("Sparkasse und Raiffeisen müssen unterschiedliche Konten sein.")
            if not org["organization"]:
                raise ValueError("Bitte den Namen der Feuerwehr eingeben.")
        except (ValueError,TypeError) as exc:
            return jsonify(error=str(exc)),400
        conn.execute("""INSERT INTO invoice_layout(id,config) VALUES(1,?)
                        ON CONFLICT(id) DO UPDATE SET config=excluded.config""",(json.dumps(layout,ensure_ascii=False),))
        conn.execute("""UPDATE app_settings SET organization=?,address=?,email=?,phone=?,iban=?,bic=? WHERE id=1""",
                     tuple(org[key] for key in INVOICE_ORG_FIELDS))
        return invoice_layout_response(layout,org)


GERMAN_MONTHS=("Januar","Februar","März","April","Mai","Juni","Juli","August","September","Oktober","November","Dezember")

def invoice_date_de(value):
    try:
        d=date.fromisoformat(str(value)[:10])
        return f"{d.day}. {GERMAN_MONTHS[d.month-1]} {d.year}"
    except (TypeError,ValueError):
        return ""


def invoice_euro(value):
    return f"{float(value or 0):,.2f}".replace(",","|").replace(".",",").replace("|",".")+" €"


def invoice_event_name(event,year):
    name=str(event or "Feuerwehrfest").strip()
    if name=="Jährliches Feuerwehrfest":
        name="Feuerwehrfest"
    return name if str(year) in name else f"{name} {year}"


def invoice_organization_genitive(name):
    name=str(name or "")
    return re.sub(r"^Freiwillige(?= Feuerwehr)","Freiwilligen",name,flags=re.IGNORECASE)


def invoice_footer_address(value):
    parts=[x.strip() for x in str(value or "").splitlines() if x.strip()]
    if len(parts)==2 and re.match(r"^(?:A[- ]*)?\d{4,5}\s",parts[-1]):
        parts.reverse()
    return " – ".join(parts)


def invoice_tax_note(org):
    return str(org.get("tax_note") or "").strip() or DEFAULT_TAX_NOTE


def visible_invoice_number(s,org):
    return str(s.get("invoice_number") or "") if org.get("show_invoice_number") else ""


def invoice_subject(s,org,event):
    return " ".join(x for x in ("Rechnung",visible_invoice_number(s,org),"Sponsoring",event) if x)


def invoice_payment_reference(s,org,layout):
    if "payment_reference_literal" in layout:return str(layout["payment_reference_literal"])
    value=(layout.get("payment_reference") or "Unterstützung {year}").replace("{year}",str(s["year"])).replace("{invoice}",visible_invoice_number(s,org))
    return value.strip(" ,-–/") or ("Unterstützung "+str(s["year"]))


def invoice_filename(s,org):
    try:
        day=date.fromisoformat(s.get("invoice_date") or "").isoformat()
    except (ValueError,TypeError):
        day=date.today().isoformat()
    company=re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", str(s.get("company") or "Sponsor")).strip(" .")[:140].rstrip(" .")
    return f"{day} Rechnung Sponsoring FFNDF {s['year']} - {company or 'Sponsor'}.pdf"


def invoice_greeting(s):
    custom=(s.get("invoice_salutation") or "").strip()
    contact=(s.get("contact") or "").strip()
    contact=re.sub(r"^(?:z\.\s*h\.\s*|zu Händen\s+)", "", contact, flags=re.I)
    if custom:
        return custom if custom[-1] in ",.!?" else custom+","
    if not contact:
        return "Sehr geehrte Damen und Herren,"
    if s.get("salutation_mode")=="du":
        name=re.sub(r"^(?:Herrn?|Frau)\s+", "", contact, flags=re.I)
        return "Hallo "+(s.get("first_name") or (name.split()[0] if name.split() else contact))+","
    if re.match(r"^Herrn?\s+",contact,re.I):
        return "Sehr geehrter Herr "+re.sub(r"^Herrn?\s+","",contact,flags=re.I)+","
    if re.match(r"^Frau\s+",contact,re.I):
        return "Sehr geehrte Frau "+contact.split(" ",1)[1]+","
    return "Guten Tag "+contact+","


def invoice_benefit_lines(s):
    """Keep the original agreed service names and their order; never add a service."""
    return list(dict.fromkeys(x.strip() for x in (s.get("benefits") or "").splitlines() if x.strip())) or ["Sponsoring des Feuerwehrfestes"]


def invoice_positions(s,fest):
    label=fest["packages"].get(s.get("package"),{}).get("label",s.get("package") or "") if fest.get("packages") else s.get("package") or ""
    lines=invoice_benefit_lines(s)
    surcharge=money(s.get("main_surcharge") or 0)
    rows=[("Werbepaket "+label.upper(),[x for x in lines if not s.get("main_sponsor") or x not in MAIN_BENEFITS],money(s["amount"])-surcharge)]
    if s.get("main_sponsor"): rows.append(("Zusatz Hauptsponsor",MAIN_BENEFITS,surcharge))
    return rows

def open_cash(s):
    return max(Decimal(0),money(s["amount"])-money(s.get("natural_value") or 0)-money(s.get("received_amount") if s.get("received_amount") is not None else (s["amount"] if s.get("paid") else 0)))

def normalized_iban(value):
    return re.sub(r"\s+","",str(value or "")).upper()

def valid_iban(value):
    iban=normalized_iban(value)
    if not re.fullmatch(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}",iban):return False
    if iban.startswith("AT") and not re.fullmatch(r"AT[0-9]{18}",iban):return False
    reordered=iban[4:]+iban[:4]
    return int("".join(str(ord(x)-55) if x.isalpha() else x for x in reordered))%97==1

def valid_bic(value):
    return bool(re.fullmatch(r"[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?",str(value or "").strip().upper()))

def raika_context(org,layout):
    # No fallback to the sponsorship/donation bank account.
    bank={**org,"iban":org.get("raika_iban",""),"bic":org.get("raika_bic",""),"bank":org.get("raika_bank","")}
    return bank,{**layout,"account_holder":org.get("raika_holder") or layout.get("account_holder") or org.get("organization")}

def raika_valid(org,layout):
    bank,letter=raika_context(org,layout)
    name=str(letter.get("account_holder") or "").strip()
    return (valid_iban(bank["iban"]) and valid_bic(bank["bic"]) and 0<len(name)<=70
            and "\n" not in name and "\r" not in name
            and normalized_iban(bank["iban"])!=normalized_iban(org.get("iban")))

def epc_payload(s,org,layout):
    # Encode the original cash amount, independent of subsequent payments.
    amount=max(Decimal(0),money(s["amount"])-money(s.get("natural_value") or 0))
    iban=re.sub(r"\s+","",org.get("iban") or "").upper()
    if amount<=0 or amount>Decimal("999999999.99") or not re.fullmatch(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}",iban):return None
    reordered=iban[4:]+iban[:4]
    if int("".join(str(ord(x)-55) if x.isalpha() else x for x in reordered))%97!=1:return None
    bic=re.sub(r"\s+","",org.get("bic") or "").upper()
    if bic and not re.fullmatch(r"[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?",bic):return None
    name=(layout.get("account_holder") or org.get("organization") or "").replace("\n"," ").strip()
    if not name or len(name)>70:return None
    ref=invoice_payment_reference(s,org,layout).replace("\n"," ")[:140]
    return "\n".join(["BCD","002","1","SCT",bic,name,iban,f"EUR{amount:.2f}","","",ref])

def payment_qr(s,org,layout):
    data=epc_payload(s,org,layout)
    if not data:return None
    from reportlab.graphics.barcode.qr import QrCodeWidget
    from reportlab.graphics.shapes import Drawing
    qr=QrCodeWidget(data,barLevel="M",barWidth=76,barHeight=76)
    d=Drawing(76,76);d.add(qr);return d

def invoice_html(s,org,layout,fest,embedded=False):
    def esc(value):
        return html.escape(str(value if value is not None else ""),quote=True)
    def lines(value):
        return esc(value).replace("\n","<br>")
    def contact(label,value):
        return f'<dt>{esc(label)}</dt><dd>{lines(value)}</dd>' if value else ""
    def img(value,css,alt):
        return f'<img class="{css}" src="{esc(value)}" alt="{alt}">' if value else ""
    year=s["year"]
    event=invoice_event_name(fest.get("event_name") or org.get("event_name"),year)
    date_text=invoice_date_de(s.get("invoice_date"))
    subject=invoice_subject(s,org,event)
    greeting=invoice_greeting(s)
    company=esc(s.get("company"))
    c=(s.get("contact") or "").strip()
    recipient=company+(f"<br>{esc(c if c.lower().startswith(('z.h.','z. h.','zu händen')) else 'z. H. '+c)}" if c else "")
    if s.get("address_addition"):
        recipient+="<br>"+lines(s["address_addition"])
    if s.get("address"):
        address=str(s["address"]).replace("\r\n","\n").replace("\r","\n")
        if "\n" not in address and ", " in address:
            address=address.replace(", ","\n")
        recipient+="<br>"+lines(address)
    logo=img(layout.get("logo"),"letter-logo","Feuerwehr-Logo") or f'<div class="fallback-logo">{esc(org["organization"])}</div>'
    signature=img(layout.get("signature"),"signature-image","Unterschrift des Kommandanten") if layout.get("use_signature") else ""
    commander=layout.get("commander_name","")
    commander_block=(f'<b>{esc(layout.get("commander_title"))}</b><br><b>{esc(commander)}</b>' if commander else "")
    details=contact("Tel:",layout.get("commander_phone"))+contact("Email:",layout.get("commander_email"))
    if layout.get("editor_name"):
        details+='<dt class="editor">Bearbeiter:</dt><dd class="editor">'+esc(layout["editor_name"])+'</dd>'
    benefits=invoice_benefit_lines(s)
    benefit_list='<ul class="invoice-benefits">'+''.join(f'<li>{esc(x)}</li>' for x in benefits)+'</ul>' 
    amount=esc(invoice_euro(s["amount"]))
    position_html="".join(f'<tr><td>{esc(label)}</td><td><ul class="invoice-benefits">'+''.join(f'<li>{esc(x)}</li>' for x in lines)+f'</ul></td><td>{esc(invoice_euro(value))}</td></tr>' for label,lines,value in invoice_positions(s,fest))
    qr_html=""
    try:
        qr=payment_qr(s,org,layout)
        if qr:
            from reportlab.graphics import renderSVG
            qr_html='<div style="float:right; margin:0 0 0 10px;width:86px">'+"<svg"+renderSVG.drawToString(qr).split("<svg",1)[1]+'</div>'
    except Exception: pass
 
    account_holder=layout.get("account_holder") or org.get("organization")
    ref=invoice_payment_reference(s,org,layout)
    # The editable organization setting controls the wording on the document.
    due_html=f'<p><b>Fällig am:</b> {esc(invoice_date_de(s["due_date"]))}</p>' if s.get("due_date") else ""
    tax_html=f'<p class="bank-tax">{lines(invoice_tax_note(org))}</p>'
    address_footer=invoice_footer_address(org.get("address"))
    footer1=" – ".join(x for x in (address_footer,("Tel "+org["phone"]) if org.get("phone") else "") if x)
    footer2=" · ".join(x for x in (("e-mail: "+org["email"]) if org.get("email") else "",("web: "+layout["website"]) if layout.get("website") else "") if x)
    pdf_link=f'<a href="/api/sponsors/{int(s["id"])}/invoice.pdf" download>PDF herunterladen</a>' if invoice_pdf_available() and s.get("id") else ""
    actions="" if embedded else f'<div class="actions"><a href="/">Zur App</a>{pdf_link}<button type="button" onclick="window.print()">Drucken / PDF sichern</button></div>'
    return f'''<!doctype html>
<html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(subject)}</title><style>
@page{{size:A4;margin:0}}
*{{box-sizing:border-box}}
body{{margin:0;color:#111;background:#edf0f3;font-family:Calibri,Carlito,"Arial",sans-serif;font-size:10.5pt;line-height:1.45}}
.actions{{max-width:210mm;margin:0 auto;padding:10px;display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}}
.actions button,.actions a{{font:inherit;text-decoration:none;padding:10px 16px;border:1px solid #a71d2a;border-radius:8px;color:#a71d2a;background:#fff;cursor:pointer}}
.actions button{{background:#a71d2a;color:#fff;font-weight:bold}}
.sheet{{width:210mm;min-height:297mm;margin:0 auto 15px;background:#fff;padding:20mm 20mm 8mm;display:flex;flex-direction:column;box-shadow:0 4px 20px #0001;overflow-wrap:anywhere}}
.letterhead{{min-height:35mm;display:flex;align-items:flex-start}}
.letter-logo{{width:73mm;height:34mm;object-fit:contain;object-position:left top;display:block}}
.fallback-logo{{font-size:20pt;font-weight:bold;color:#a71d2a;max-width:105mm;padding:4mm 0}}
.address-row{{display:grid;grid-template-columns:55% minmax(0,1fr);gap:3mm;min-height:42mm;margin-top:1mm}}
.recipient{{padding-top:5mm;font-weight:700;line-height:1.48}}
.commander{{font-size:8.5pt;line-height:1.55}}
.commander dl{{display:grid;grid-template-columns:23mm minmax(0,1fr);gap:1mm 1mm;margin:5mm 0 0}}
.commander dt{{font-weight:bold}}.commander dd{{margin:0}}.commander .editor{{margin-top:5mm}}
.date{{text-align:right;margin:4mm 0 0;padding-right:0}}
.subject{{margin:0 0 5mm}}.subject b{{margin-right:2mm}}
.greeting{{margin:0 0 4mm}}
.intro{{margin:0 0 9mm}}
.position-table{{width:100%;border-collapse:collapse;table-layout:fixed;text-align:center;break-inside:avoid}}
.position-table th{{font-weight:bold;font-size:11pt;border-bottom:1px solid #111;padding:0 1mm 0.5mm}}
.position-table th:first-child{{width:29%}}.position-table th:nth-child(2){{width:43%}}.position-table th:last-child{{width:28%}}
.position-table td{{padding:4mm 2mm;vertical-align:top}}
.position-table td:first-child{{font-weight:bold}}
.position-table td:nth-child(2){{font-size:10pt;text-align:left}}
.invoice-benefits{{list-style:disc;margin:0 0 0 16mm;padding:0 0 0 4mm;line-height:1.35}}
.invoice-benefits li{{margin:0;padding:0;break-inside:avoid}}
.position-table tbody tr{{height:35mm}}
.total-row{{display:grid;grid-template-columns:43% 29% 28%;margin-top:10mm;align-items:end;break-inside:avoid}}
.total-row strong{{text-align:center;border-bottom:3px double #111;padding:0 0 1mm;font-size:10.5pt}}
.total-row strong:first-of-type{{grid-column:2}}
.signoff{{margin-top:1mm;break-inside:avoid}}
.signature-space{{height:20mm;display:flex;align-items:center}}
.signature-image{{width:49mm;height:18mm;object-fit:contain;object-position:left center;display:block}}
.signer{{font-weight:bold;margin:0}}
.bank{{margin-top:6mm;break-inside:avoid;line-height:1.25}}
.bank p{{margin:0}}
.bank-details{{display:grid;grid-template-columns:minmax(0,3fr) minmax(0,2fr);gap:0 4mm;align-items:start}}
.bank .bank-tax{{font-size:9pt;line-height:1.25;margin:1.8mm 0 0}}

.footer{{margin-top:auto;text-align:center;font-size:10pt;padding-top:8mm;line-height:1.4}}
.footer p{{margin:0}}
@media screen and (max-width:800px){{
 body{{font-size:14px}}.sheet{{width:100%;min-height:0;padding:16px;margin:0;box-shadow:none}}.actions{{position:sticky;top:0;background:#edf0f3;z-index:2}}
 .letterhead{{min-height:0;margin-bottom:12px}}.letter-logo{{width:65mm;max-width:80%;height:auto}}
 .address-row{{grid-template-columns:1fr;min-height:0;gap:12px}}.recipient{{padding-top:0}}.commander{{font-size:12px}}.commander dl{{margin:6px 0 0;grid-template-columns:85px minmax(0,1fr)}}.commander .editor{{margin-top:3px}}
 .date{{padding-right:0;margin-top:16px}}.subject{{margin-bottom:14px}}.intro{{margin-bottom:16px}}
 .position-table th{{font-size:12px}}.position-table td{{padding:10px 4px;font-size:12px}}.position-table td:nth-child(2){{font-size:12px}}.invoice-benefits{{margin-left:3px}}
 .position-table tbody tr{{height:auto}}.total-row{{margin-top:12px;grid-template-columns:20% 45% 35%}}.total-row strong{{font-size:13px}}.bank{{margin-top:16px}}.bank-details{{grid-template-columns:1fr;gap:2px}}.bank .bank-tax{{font-size:12px;line-height:1.3}}.footer{{font-size:12px}}
}}
@media print{{
 body{{background:#fff}}.actions{{display:none!important}}.sheet{{width:210mm;min-height:296.5mm;margin:0;padding:20mm 20mm 8mm;box-shadow:none}}
 .position-table,.total-row,.signoff,.bank,.footer{{break-inside:avoid}}
}}
</style></head><body>
{actions}
<main class="sheet">
<header class="letterhead">{logo}</header>
<section class="address-row"><div class="recipient">{recipient}</div><div class="commander">{commander_block}<dl>{details}</dl></div></section>
<p class="date">{esc(layout.get("place") or "Niederndorf")} am, {esc(date_text)}</p>
<p class="subject"><b>Betreff:</b> {esc(subject)}</p>
<p class="greeting">{esc(greeting)}</p>
<p class="intro">im Namen der {esc(invoice_organization_genitive(org["organization"]))} bedanke ich mich sehr herzlich für die Unterstützung im Zuge unseres Feuerwehrfestes {("und bitte um Überweisung des offenen Geldbetrags für folgende Positionen:" if open_cash(s)>0 else ". Folgende Positionen wurden vereinbart:")}</p>
<table class="position-table"><thead><tr><th>Schaltung</th><th>Leistungen</th><th>Zwischensumme</th></tr></thead>
<tbody>{position_html}</tbody></table>
<div class="total-row"><strong>Gesamtsumme:</strong><strong>{amount}</strong></div>
<section class="signoff"><div class="signature-space">{signature}</div>{f'<p class="signer">{esc(commander)}</p>' if commander else '<p class="signer">Kommandant</p>'}</section>
<section class="bank">{qr_html}<p><b>Bankdaten:</b></p><p>{esc(account_holder)}</p><div class="bank-details"><p><b>IBAN:</b> {esc(org.get("iban"))}</p><p><b>BIC:</b> {esc(org.get("bic"))}</p><p><b>Verwendungszweck:</b> {esc(ref)}</p>{due_html}</div>{tax_html}</section>
<footer class="footer"><p>{esc(footer1)}</p><p>{esc(footer2)}</p></footer>
</main></body></html>'''


@app.get("/api/sponsors/<int:sponsor_id>/invoice")
@require_user
def api_sponsor_invoice(sponsor_id):
    with db_connect() as conn:
        s=conn.execute("SELECT * FROM sponsors WHERE id=?",(sponsor_id,)).fetchone()
        if not s:
            return jsonify(error="Sponsor nicht gefunden."),404
        if not s.get("invoice_number"):
            return jsonify(error="Bitte zuerst eine Rechnungsnummer in der App erstellen."),409
        org=conn.execute("SELECT * FROM app_settings WHERE id=1").fetchone()
        if not org.get("address") or not org.get("iban"):
            return jsonify(error="Bitte zuerst Adresse und IBAN in den Einstellungen ergänzen."),400
        layout=get_invoice_layout(conn)
        fest=fest_config(conn,s["year"])
    if request.args.get("html")!="1" and layout.get("background_pdf") and invoice_background_available():
        try:
            content=invoice_pdf(s,org,layout,fest)
            archive_invoice(s,org,content)
            return Response(content,mimetype="application/pdf",headers={"Content-Disposition":"inline; filename=\"Rechnung.pdf\""})
        except Exception:
            pass
    return Response(invoice_html(s,org,layout,fest,embedded=request.args.get("embedded")=="1"),mimetype="text/html")


# Optional print-engine dependency. HTML A4 printing remains available without it.
def invoice_pdf_available():
    try:
        from reportlab.pdfgen import canvas
        return True
    except ImportError:
        return False


def invoice_preview_available():
    if not shutil.which("pdftoppm") or not invoice_pdf_available():
        return False
    try:
        from pypdf import PdfReader
        return True
    except ImportError:
        return False


def invoice_page_image(content,page_number):
    """Render a complete A4 PDF page locally. No private files written or uploaded."""
    from pypdf import PdfReader
    count=len(PdfReader(io.BytesIO(content)).pages)
    if not 1<=page_number<=count:
        raise IndexError("Seite nicht vorhanden.")
    renderer=shutil.which("pdftoppm")
    if not renderer:
        raise RuntimeError("PDF-Vorschau nicht verfügbar.")
    out=subprocess.run([renderer,"-f",str(page_number),"-l",str(page_number),
                        "-singlefile","-scale-to","1800","-jpeg","-jpegopt","quality=94","-"],
                       input=content,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=30,check=True)
    if not out.stdout.startswith(b"\xff\xd8") or len(out.stdout)>12*1024*1024:
        raise RuntimeError("PDF-Vorschau konnte nicht erzeugt werden.")
    return out.stdout,count


def invoice_pdf(s,org,layout,fest):
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT,TA_CENTER,TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas
    from reportlab.platypus import Paragraph, Table, TableStyle, SimpleDocTemplate, Spacer, KeepTogether, Image
    # Carlito is metrically compatible with the supplied Calibri letterhead.
    normal,bold="Helvetica","Helvetica-Bold"
    for folder in (Path("/usr/share/fonts/truetype/crosextra"),Path("/usr/share/fonts/truetype/carlito"),Path("/usr/share/fonts/truetype/artifacts/carlito")):
        try:
            regular=next((x for x in folder.glob("*.ttf") if "regular" in x.name.lower()),None)
            heavy=next((x for x in folder.glob("*.ttf") if "bold" in x.name.lower() and "italic" not in x.name.lower()),None)
            if regular and heavy:
                pdfmetrics.registerFont(TTFont("FFNDfCarlito",str(regular)))
                pdfmetrics.registerFont(TTFont("FFNDfCarlito-Bold",str(heavy)))
                pdfmetrics.registerFontFamily("FFNDfCarlito",normal="FFNDfCarlito",bold="FFNDfCarlito-Bold")
                normal,bold="FFNDfCarlito","FFNDfCarlito-Bold"
                break
        except (OSError,ValueError):
            pass
    def esc(value):
        return html.escape(str(value if value is not None else ""),quote=False).replace("\n","<br/>")
    def para(markup,size=11,weight=False,align=TA_LEFT,leading=None):
        return Paragraph(markup,ParagraphStyle("invoice",fontName=bold if weight else normal,fontSize=size,
                         leading=leading or size*1.32,alignment=align,spaceBefore=0,spaceAfter=0,
                         splitLongWords=True,textColor=colors.black))
    def asset(key):
        value=layout.get(key) or ""
        return io.BytesIO(base64.b64decode(value.split(",",1)[1])) if value else None
    W,H=A4;left=58.4;right=W-56;body_w=right-left
    year=s["year"]
    event=invoice_event_name(fest.get("event_name") or org.get("event_name"),year)
    subject=invoice_subject(s,org,event)
    company=esc(s.get("company"))
    c=(s.get("contact") or "").strip()
    if c:company+="<br/>"+esc(c if c.lower().startswith(("z.h.","z. h.","zu händen")) else "z. H. "+c)
    if s.get("address_addition"):company+="<br/>"+esc(s["address_addition"])
    address=str(s.get("address") or "").replace("\r\n","\n").replace("\r","\n")
    if "\n" not in address:address=address.replace(", ","\n")
    if address:company+="<br/>"+esc(address)
    greeting=invoice_greeting(s)
    benefits=invoice_benefit_lines(s)
    amount=invoice_euro(s["amount"])
    commander=layout.get("commander_name","")
    intro="im Namen der "+esc(invoice_organization_genitive(org["organization"]))+" bedanke ich mich sehr herzlich für die Unterstützung im Zuge unseres Feuerwehrfestes "+("und bitte um Überweisung des offenen Geldbetrags für folgende Positionen:" if open_cash(s)>0 else ". Folgende Positionen wurden vereinbart:")
    account=layout.get("account_holder") or org.get("organization")
    ref=invoice_payment_reference(s,org,layout)
    bank_due="<b>Fällig am:</b> "+esc(invoice_date_de(s["due_date"])) if s.get("due_date") else ""
    footer1=" – ".join(x for x in (invoice_footer_address(org.get("address")),("Tel "+org["phone"]) if org.get("phone") else "") if x)
    footer2=" · ".join(x for x in (("e-mail: "+org["email"]) if org.get("email") else "",("web: "+layout["website"]) if layout.get("website") else "") if x)
    def footer(c,_doc=None):
        a,b=para(esc(footer1),10,align=TA_CENTER),para(esc(footer2),10,align=TA_CENTER)
        _,ah=a.wrap(body_w,1000);_,bh=b.wrap(body_w,1000)
        a.drawOn(c,left,23+bh);b.drawOn(c,left,21)
    # First measure all variable text. Use precise original letter coordinates whenever it fits.
    recipient=para(company,11,True,leading=14.5)
    cmd_title=para(esc(layout.get("commander_title") or "KOMMANDANT")+"<br/>"+esc(commander),9,True,leading=14.5)
    cmd_fields=[]
    for label,key in (("Tel:","commander_phone"),("Email:","commander_email"),("Bearbeiter:","editor_name")):
        if layout.get(key):
            cmd_fields.append((label,para(esc(layout[key]),9,leading=13)))
    datep=para(esc(layout.get("place") or "Niederndorf")+" am, "+esc(invoice_date_de(s.get("invoice_date"))),11,align=TA_RIGHT)
    subjectp=para("<b>Betreff:</b> &nbsp; "+esc(subject),11)
    greetingp=para(esc(greeting))
    introp=para(intro)
    cols=[137,204,body_w-341]
    heading=[para("Schaltung",12,True,TA_CENTER),para("Leistungen",12,True,TA_CENTER),para("Zwischensumme",12,True,TA_CENTER)]
    # Separate paragraphs allow clean bullet alignment, hanging indents and
    # row splitting for unusually long lists in the flexible PDF version.
    benefit_style=ParagraphStyle("invoiceBenefit",fontName=normal,fontSize=10.5,leading=13,
                                  alignment=TA_LEFT,leftIndent=55,bulletIndent=45,
                                  firstLineIndent=0,spaceBefore=0,spaceAfter=0,
                                  splitLongWords=True,textColor=colors.black)
    benefit_paragraphs=[Paragraph(esc(x),benefit_style,bulletText="•") for x in benefits]
    row=[para("Werbepaket "+esc(str(s.get("package") or "").upper()),11,True,TA_CENTER),
         benefit_paragraphs,para(esc(amount),11,False,TA_CENTER)]
    rows=[[para(esc(label),11,True,TA_CENTER),[Paragraph(esc(x),benefit_style,bulletText="•") for x in ls] or [para("")],para(esc(invoice_euro(value)),11,False,TA_CENTER)] for label,ls,value in invoice_positions(s,fest)]
    row=rows[0]
    total1=para("Gesamtsumme:",11,True,TA_CENTER);total2=para(esc(amount),11,True,TA_CENTER)
    signer=para(esc(commander or "Kommandant"),11,True)
    # Compact bank block: account holder spans the page, followed by two aligned
    # columns. The editable tax note remains a full-width, separate paragraph.
    def bank_line(text):return para(text,10.5,leading=12.5)
    qr=payment_qr(s,org,layout)
    bw=body_w-84 if qr else body_w
    bank_details=Table([
        [bank_line("<b>Bankdaten:</b>"),""],
        [bank_line(esc(account)),""],
        [bank_line("<b>IBAN:</b> "+esc(org.get("iban"))),bank_line("<b>BIC:</b> "+esc(org.get("bic")))],
        [bank_line("<b>Verwendungszweck:</b> "+esc(ref)),bank_line(bank_due) if bank_due else ""],
    ],colWidths=[bw*.60,bw*.40],hAlign="LEFT",splitByRow=1,splitInRow=1,
      style=TableStyle([("SPAN",(0,0),(1,0)),("SPAN",(0,1),(1,1)),
        ("VALIGN",(0,0),(-1,-1),"TOP"),("LEFTPADDING",(0,0),(-1,-1),0),
        ("RIGHTPADDING",(0,0),(-1,-1),0),("TOPPADDING",(0,0),(-1,-1),0),
        ("BOTTOMPADDING",(0,0),(-1,-1),0),("RIGHTPADDING",(0,2),(0,3),12)]))
    if qr:
        bank_details=Table([[bank_details,qr]],colWidths=[body_w-84,84],style=[("VALIGN",(0,0),(-1,-1),"TOP"),("LEFTPADDING",(0,0),(-1,-1),0)])
    bank_parts=[bank_details,Spacer(1,5),para(esc(invoice_tax_note(org)),9,leading=11)]

    def height(p,w):return p.wrap(w,10000)[1]
    cmd_bottom=164+height(cmd_title,206)+14
    cmd_positions=[]
    for label,p in cmd_fields:
        if label=="Bearbeiter:":cmd_bottom+=10
        cmd_positions.append((label,p,cmd_bottom))
        cmd_bottom+=max(13,height(p,right-398))+2
    address_end=max(177+height(recipient,255),cmd_bottom)
    date_top=max(293,address_end+23);subject_top=date_top+height(datep,body_w)+1
    greeting_top=subject_top+height(subjectp,body_w)+14
    intro_top=greeting_top+height(greetingp,body_w)+14
    header_top=max(424,intro_top+height(introp,body_w)+25)
    line_top=header_top+max(height(x,w-4) for x,w in zip(heading,cols))+1
    content_top=line_top+14
    def cell_height(cell,w):
        return sum(height(p,w) for p in cell) if isinstance(cell,list) else height(cell,w)
    row_h=sum(max(cell_height(x,w-9) for x,w in zip(r,cols))+8 for r in rows)-8
    total_top=max(570,content_top+row_h+23)
    signature_top=total_top+18
    sign_top=signature_top+56
    bank_top=max(678,sign_top+height(signer,body_w)+18)
    bank_h=sum(height(part,body_w) for part in bank_parts)
    # When extra payment/tax terms are present, recover unused vertical space before switching pages.
    if bank_top+bank_h>780:
        available=max(0,bank_top-(sign_top+height(signer,body_w)+10))
        bank_top-=min(available,bank_top+bank_h-780)
    footer_h=height(para(esc(footer1),10,align=TA_CENTER),body_w)+height(para(esc(footer2),10,align=TA_CENTER),body_w)
    if bank_top+bank_h<=H-25-footer_h-6:
        background=layout.get("background_pdf") or ""
        use_background=bool(background and invoice_background_available() and
                            date_top<=293.5 and total_top<=570 and bank_top+bank_h<=780)
        buf=io.BytesIO();cv=canvas.Canvas(buf,pagesize=A4,invariant=1)
        cv.setTitle(subject);cv.setAuthor(str(org["organization"]))
        def draw(p,x,top,w):
            ph=height(p,w);p.drawOn(cv,x,H-top-ph);return ph
        if not use_background:
            logo=asset("logo")
            if logo:cv.drawImage(ImageReader(logo),56.2,H-57.8-96,width=206.9,height=96,preserveAspectRatio=True,anchor="sw",mask="auto")
            else:draw(para(esc(org["organization"]),20,True),left,58,350)
            draw(cmd_title,329.6,164,right-329.6)
            for label,p,top in cmd_positions:
                draw(para(esc(label),9,True),329.6,top,65);draw(p,398,top,right-398)
        draw(recipient,left,177,255)
        draw(datep,left,date_top,body_w)
        draw(subjectp,left,subject_top,body_w);draw(greetingp,left,greeting_top,body_w);draw(introp,left,intro_top,body_w)
        x=left
        for p,w in zip(heading,cols):draw(p,x+2,header_top,w-4);x+=w
        cv.setLineWidth(.6);cv.line(left,H-line_top,right,H-line_top)
        row_top=content_top
        for r in rows:
            x=left
            for cell,w in zip(r,cols):
                top=row_top
                for p in (cell if isinstance(cell,list) else [cell]): top+=draw(p,x+4,top,w-9)
                x+=w
            row_top+=max(cell_height(x,w-9) for x,w in zip(r,cols))+8
        draw(total1,left+cols[0]+cols[1]*.27,total_top,cols[1]*.73)
        draw(total2,left+cols[0]+cols[1],total_top,cols[2])
        y=H-(total_top+16);cv.line(264,y,right,y);cv.line(264,y-2,right,y-2)
        if not use_background:
            if layout.get("use_signature") and layout.get("signature"):
                cv.drawImage(ImageReader(asset("signature")),56.3,H-signature_top-50.2,width=139.1,height=50.2,preserveAspectRatio=True,anchor="sw",mask="auto")
            draw(signer,left,sign_top,body_w)
            footer(cv)
        top=bank_top
        for part in bank_parts:
            top+=draw(part,left,top,body_w)
        cv.showPage();cv.save()
        return merge_invoice_background(buf.getvalue(),background,subject,str(org["organization"])) if use_background else buf.getvalue()
    # Long addresses or many agreed benefits flow to further pages instead of being clipped.
    buf=io.BytesIO();doc=SimpleDocTemplate(buf,pagesize=A4,leftMargin=left,rightMargin=W-right,topMargin=55,bottomMargin=max(70,footer_h+35),title=subject,author=str(org["organization"]),invariant=1)
    flow=[]
    logo=asset("logo")
    if logo:
        im=Image(logo,width=206.9,height=96,kind="proportional");im.hAlign="LEFT";flow.append(im)
    else:flow.append(para(esc(org["organization"]),20,True))
    right_text=esc(layout.get("commander_title"))+"<br/>"+esc(commander)
    for label,key in (("Tel:","commander_phone"),("Email:","commander_email"),("Bearbeiter:","editor_name")):
        if layout.get(key):right_text+="<br/>"+esc(label)+" "+esc(layout[key])
    pair=Table([[recipient,para(right_text,9)]],colWidths=[body_w*.55,body_w*.45],style=[("VALIGN",(0,0),(-1,-1),"TOP"),("LEFTPADDING",(0,0),(-1,-1),0)])
    flow.extend([Spacer(1,12),pair,Spacer(1,12),datep,subjectp,Spacer(1,12),greetingp,Spacer(1,12),introp,Spacer(1,20)])
    table=Table([heading,*rows],colWidths=cols,repeatRows=1,splitByRow=1,splitInRow=1,
          style=TableStyle([("LINEBELOW",(0,0),(-1,0),.6,colors.black),("VALIGN",(0,0),(-1,-1),"TOP"),("TOPPADDING",(0,1),(-1,1),12),("BOTTOMPADDING",(0,1),(-1,1),12)]))
    flow.append(table)
    totals=Table([["",total1,total2]],colWidths=cols,style=[("LINEBELOW",(1,0),(2,0),1,colors.black)])
    flow.extend([Spacer(1,15),totals,Spacer(1,12)])
    sign=[]
    if layout.get("use_signature") and layout.get("signature"):
        im=Image(asset("signature"),width=139.1,height=50.2,kind="proportional");im.hAlign="LEFT";sign.append(im)
    else:sign.append(Spacer(1,45))
    sign.append(signer);flow.append(KeepTogether(sign));flow.append(Spacer(1,18))
    # Keep ordinary payment details together; very long custom tax notes may flow.
    if bank_h<200:
        flow.append(KeepTogether(bank_parts))
    else:
        flow.extend(bank_parts)
    doc.build(flow,onFirstPage=footer,onLaterPages=footer)
    return buf.getvalue()


# SMTP settings are stored only in the private SQLite database (and its backups).
MAIL_DEFAULTS={"host":"","port":587,"security":"starttls","username":"","password":"","sender":"","sender_name":"","signature":""}


def mail_settings(conn):
    row=conn.execute("SELECT config FROM mail_settings WHERE id=1").fetchone()
    return {**MAIL_DEFAULTS,**(json.loads(row["config"]) if row else {})}


def mail_ready(cfg):
    return bool(cfg["host"] and cfg["sender"] and cfg["username"] and cfg["password"])


def valid_mail_address(value):
    if not isinstance(value,str) or len(value)>254 or not re.fullmatch(r"[^\s<>@,;]+@[^\s<>@,;]+\.[^\s<>@,;]+",value):
        raise ValueError("Bitte eine gültige einzelne E-Mail-Adresse eingeben.")
    try:
        Address(addr_spec=value)
    except (ValueError,TypeError):
        raise ValueError("Bitte eine gültige E-Mail-Adresse eingeben.")
    return value


@app.get("/api/mail/settings")
@require_user
def api_mail_settings_get():
    if request.user["role"]!="admin":
        return jsonify(error="Nur Administratoren können E-Mail-Einstellungen einsehen."),403
    with db_connect() as conn:
        cfg=mail_settings(conn)
    ready=mail_ready(cfg)
    cfg.pop("password")
    return jsonify(settings=cfg,configured=ready)


@app.put("/api/mail/settings")
@require_user
def api_mail_settings_put():
    if request.user["role"]!="admin":
        return jsonify(error="Nur Administratoren können E-Mail-Einstellungen ändern."),403
    data=request.get_json(silent=True) or {}
    if not isinstance(data,dict):
        return jsonify(error="Ungültige Einstellungen."),400
    try:
        with db_connect() as conn:
            cfg=mail_settings(conn)
            for key,limit in (("host",253),("sender",254),("sender_name",250),("username",254),("signature",4000)):
                value=data.get(key,cfg[key])
                if not isinstance(value,str) or len(value)>limit or (key!="signature" and ("\n" in value or "\r" in value)):
                    raise ValueError("Ungültiges Feld in den E-Mail-Einstellungen.")
                cfg[key]=value.strip()
            if cfg["host"] and not re.fullmatch(r"[a-zA-Z0-9.-]+",cfg["host"]):
                raise ValueError("SMTP-Server ohne http:// oder Port eingeben.")
            if cfg["sender"]:valid_mail_address(cfg["sender"])
            cfg["port"]=int(data.get("port",cfg["port"]))
            cfg["security"]=data.get("security",cfg["security"])
            if cfg["security"] not in ("ssl","starttls") or cfg["port"] not in (465,587,25,2525):
                raise ValueError("Bitte einen verschlüsselten SMTP-Zugang und gültigen Port auswählen.")
            password=data.get("password","")
            if not isinstance(password,str) or len(password)>2048:
                raise ValueError("Ungültiges SMTP-Passwort.")
            if data.get("clear_password") is True:cfg["password"]=""
            if password:cfg["password"]=password
            conn.execute("INSERT INTO mail_settings(id,config) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET config=excluded.config",(json.dumps(cfg,ensure_ascii=False),))
        return jsonify(ok=True,configured=mail_ready(cfg))
    except (ValueError,TypeError,OverflowError) as exc:
        return jsonify(error=str(exc)),400


def invoice_mail_data(conn,sponsor_id):
    s=conn.execute("SELECT * FROM sponsors WHERE id=?",(sponsor_id,)).fetchone()
    if not s:raise LookupError("Sponsor nicht gefunden.")
    if not s.get("invoice_number"):raise ValueError("Bitte zuerst die Rechnung öffnen.")
    org=conn.execute("SELECT * FROM app_settings WHERE id=1").fetchone()
    if not org.get("address") or not org.get("iban"):
        raise ValueError("Bitte zuerst Adresse und IBAN ergänzen.")
    logo=conn.execute("SELECT l.filename,a.content FROM sponsor_logos l JOIN logo_assets a ON a.digest=l.digest WHERE l.sponsor_id=?",(sponsor_id,)).fetchone()
    return s,org,get_invoice_layout(conn),fest_config(conn,s["year"]),mail_settings(conn),logo


def draft_invoice_mail(s,org,layout,fest,cfg,logo=None):
    event=invoice_event_name(fest.get("event_name") or org.get("event_name"),s["year"])
    informal=s.get("salutation_mode")=="du" and bool((s.get("contact") or "").strip())
    thanks="vielen Dank für deine Unterstützung unseres Feuerwehrfestes. Anbei sende ich dir die Rechnung für dein Sponsoring." if informal else "vielen Dank für Ihre Unterstützung unseres Feuerwehrfestes. Anbei sende ich Ihnen die Rechnung für Ihr Sponsoring."
    if logo:
        thanks+="\n\n"+("Passt dein Logo im Anhang noch oder kannst du mir bei Bedarf eine aktuelle Version schicken?" if informal else "Ist Ihr Logo im Anhang noch aktuell? Falls nicht, senden Sie mir bitte die neue Version.")
    else:
        thanks+="\n\n"+("Bitte schick mir noch dein aktuelles Firmenlogo bzw. bestätige, dass kein Logo benötigt wird." if informal else "Bitte senden Sie mir Ihr aktuelles Firmenlogo oder bestätigen Sie, dass kein Logo benötigt wird.")
    signature=cfg["signature"] or "\n".join(x for x in (layout.get("editor_name"),org.get("organization"),org.get("email"),org.get("phone")) if x)
    return {"recipient":s.get("email") or "","subject":invoice_subject(s,org,event),"body":invoice_greeting(s)+"\n\n"+thanks+"\n\nMit freundlichen Grüßen\n"+signature,"filename":invoice_filename(s,org),"logo_filename":logo["filename"] if logo else "","configured":mail_ready(cfg),"sender":cfg["sender"]}


@app.get("/api/sponsors/<int:sponsor_id>/invoice-mail")
@require_user
def api_invoice_mail_draft(sponsor_id):
    try:
        with db_connect() as conn:
            args=invoice_mail_data(conn,sponsor_id)
        return jsonify(draft=draft_invoice_mail(*args))
    except LookupError as exc:
        return jsonify(error=str(exc)),404
    except ValueError as exc:
        return jsonify(error=str(exc)),400


@app.post("/api/sponsors/<int:sponsor_id>/invoice-mail")
@require_user
def api_invoice_mail_send(sponsor_id):
    data=request.get_json(silent=True) or {}
    try:
        if not isinstance(data,dict):raise ValueError("Ungültiger Entwurf.")
        recipient=valid_mail_address(data.get("recipient",""))
        subject=data.get("subject","")
        body=data.get("body","")
        if not isinstance(subject,str) or not subject.strip() or len(subject)>300 or "\r" in subject or "\n" in subject:
            raise ValueError("Bitte einen gültigen Betreff eingeben.")
        if not isinstance(body,str) or not body.strip() or len(body)>18000:
            raise ValueError("Bitte einen gültigen Nachrichtentext eingeben.")
        with db_connect() as conn:
            s,org,layout,fest,cfg,logo=invoice_mail_data(conn,sponsor_id)
        if not mail_ready(cfg):raise ValueError("E-Mail-Versand bitte zuerst in den Einstellungen einrichten.")
        message=EmailMessage()
        message["From"]=Address(cfg["sender_name"] or org["organization"],addr_spec=cfg["sender"])
        message["To"]=recipient
        message["Subject"]=subject.strip()
        message.set_content(body)
    except LookupError as exc:
        return jsonify(error=str(exc)),404
    except (ValueError,TypeError) as exc:
        return jsonify(error=str(exc)),400
    try:
        content=invoice_pdf(s,org,layout,fest)
        message.add_attachment(content,maintype="application",subtype="pdf",filename=invoice_filename(s,org))
        if logo:message.add_attachment(logo["content"],maintype="application",subtype="octet-stream",filename=logo["filename"])
    except Exception:
        return jsonify(error="Rechnung konnte nicht als PDF erstellt werden. Es wurde nichts versendet."),503
    try:
        context=ssl.create_default_context()
        smtp=smtplib.SMTP_SSL(cfg["host"],cfg["port"],timeout=20,context=context) if cfg["security"]=="ssl" else smtplib.SMTP(cfg["host"],cfg["port"],timeout=20)
        with smtp as server:
            if cfg["security"]=="starttls":
                server.ehlo();server.starttls(context=context);server.ehlo()
            server.login(cfg["username"],cfg["password"])
            refused=server.send_message(message)
            if refused:raise smtplib.SMTPException("Recipient refused")
    except (OSError,smtplib.SMTPException,ValueError):
        return jsonify(error="Versand konnte nicht bestätigt werden. SMTP-Einstellungen und Postfach prüfen, bevor du erneut sendest."),502
    try:
        archive_invoice(s,org,content)
        with db_connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current=conn.execute("SELECT * FROM sponsors WHERE id=?",(sponsor_id,)).fetchone()
            if current:
                stamp=datetime.now(timezone.utc).isoformat()
                status=workflow_status(current,invoice_sent=True)
                conn.execute("UPDATE sponsors SET invoice_sent_at=?,status=?,updated_at=CURRENT_TIMESTAMP,updated_by=? WHERE id=?",(stamp,status,request.user["display_name"],sponsor_id))
            else:
                return jsonify(ok=True,warning="E-Mail angenommen, Sponsor inzwischen nicht mehr vorhanden.")
    except sqlite3.Error:
        return jsonify(ok=True,warning="E-Mail angenommen; Status konnte nicht gespeichert werden. Bitte manuell vermerken, nicht erneut senden.")
    return jsonify(ok=True,status=status)


@app.get("/api/sponsors/<int:sponsor_id>/invoice.pdf")
@require_user
def api_sponsor_invoice_pdf(sponsor_id):
    if not invoice_pdf_available():
        return jsonify(error="PDF-Direktexport nicht verfügbar. Bitte Druckansicht verwenden."),503
    with db_connect() as conn:
        s=conn.execute("SELECT * FROM sponsors WHERE id=?",(sponsor_id,)).fetchone()
        if not s:
            return jsonify(error="Sponsor nicht gefunden."),404
        if not s.get("invoice_number"):
            return jsonify(error="Bitte zuerst eine Rechnungsnummer in der App erstellen."),409
        org=conn.execute("SELECT * FROM app_settings WHERE id=1").fetchone()
        if not org.get("address") or not org.get("iban"):
            return jsonify(error="Bitte zuerst Adresse und IBAN in den Einstellungen ergänzen."),400
        layout=get_invoice_layout(conn);fest=fest_config(conn,s["year"])
    try:
        content=invoice_pdf(s,org,layout,fest)
    except Exception:
        return jsonify(error="PDF konnte nicht erstellt werden. Bitte Druckansicht verwenden."),500
    archive_invoice(s,org,content)
    filename=invoice_filename(s,org)
    return Response(content,mimetype="application/pdf",headers={"Content-Disposition":"attachment; filename=\"Rechnung.pdf\"; filename*=UTF-8''"+quote(filename,safe="")})


@app.get("/api/sponsors/<int:sponsor_id>/invoice-preview/<int:page_number>")
@require_user
def api_sponsor_invoice_preview(sponsor_id,page_number):
    if not invoice_preview_available():
        return jsonify(error="Ganzseitenvorschau benötigt Poppler und die PDF-Pakete."),503
    if page_number<1:
        return jsonify(error="Seite nicht vorhanden."),404
    with db_connect() as conn:
        s=conn.execute("SELECT * FROM sponsors WHERE id=?",(sponsor_id,)).fetchone()
        if not s:
            return jsonify(error="Sponsor nicht gefunden."),404
        if not s.get("invoice_number"):
            return jsonify(error="Bitte zuerst eine Rechnung in der App erstellen."),409
        org=conn.execute("SELECT * FROM app_settings WHERE id=1").fetchone()
        if not org.get("address") or not org.get("iban"):
            return jsonify(error="Bitte zuerst Adresse und IBAN in den Einstellungen ergänzen."),400
        layout=get_invoice_layout(conn);fest=fest_config(conn,s["year"])
    try:
        content=invoice_pdf(s,org,layout,fest)
        if page_number==1:archive_invoice(s,org,content)
        image,count=invoice_page_image(content,page_number)
    except IndexError:
        return jsonify(error="Seite nicht vorhanden."),404
    except Exception:
        return jsonify(error="Ganzseitenvorschau konnte nicht erstellt werden. Bitte PDF speichern."),500
    return Response(image,mimetype="image/jpeg",headers={"X-FFNDF-Page-Count":str(count),"Cache-Control":"no-store"})


@app.get("/api/settings")
@require_user
def api_settings_get():
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM app_settings WHERE id=1")
            row = cur.fetchone()
    return jsonify(settings=settings_dict(row))


@app.put("/api/settings")
@require_user
def api_settings_put():
    if request.user["role"] != "admin":
        return jsonify(error="Nur Administratoren können die Organisationseinstellungen ändern."), 403
    data = (request.get_json(silent=True) or {}).get("settings", {})
    if not isinstance(data,dict):
        return jsonify(error="Ungültige Einstellungen."),400
    if "show_invoice_number" in data and not isinstance(data["show_invoice_number"],bool):
        return jsonify(error="Ungültige Rechnungsnummer-Einstellung."),400
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        old=conn.execute("SELECT * FROM app_settings WHERE id=1").fetchone()
        bank={}
        for key in ("raika_iban","raika_bic","raika_bank","raika_holder"):
            value=data.get(key,old.get(key,""))
            if not isinstance(value,str) or len(value)>200 or any(c in value for c in "\r\n"):
                return jsonify(error="Ungültige Raiffeisen-Bankdaten."),400
            bank[key]=value.strip()
        bank["raika_iban"]=normalized_iban(bank["raika_iban"])
        bank["raika_bic"]=bank["raika_bic"].upper()
        if bank["raika_iban"] and not valid_iban(bank["raika_iban"]):
            return jsonify(error="Raiffeisen-IBAN ungültig. Bitte Prüfziffer kontrollieren."),400
        if bank["raika_bic"] and not valid_bic(bank["raika_bic"]):
            return jsonify(error="Raiffeisen-BIC ungültig."),400
        if bank["raika_iban"] and bank["raika_iban"]==normalized_iban(data.get("iban","")):
            return jsonify(error="Sparkasse und Raiffeisen müssen unterschiedliche Konten sein."),400
        if len(bank["raika_holder"])>70:
            return jsonify(error="Kontoinhaber maximal 70 Zeichen."),400
        conn.execute("UPDATE app_settings SET raika_iban=?,raika_bic=?,raika_bank=?,raika_holder=? WHERE id=1",
                     tuple(bank[key] for key in ("raika_iban","raika_bic","raika_bank","raika_holder")))
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE app_settings SET organization=?,event_name=?,address=?,email=?,phone=?,iban=?,bic=?,bank=?,
                   invoice_prefix=?,tax_note=?,default_due_days=?,
                   show_invoice_number=COALESCE(?,show_invoice_number) WHERE id=1""",
                (
                    str(data.get("organization", "Feuerwehr Niederndorf")), str(data.get("event_name", "Jährliches Feuerwehrfest")),
                    str(data.get("address", "")), str(data.get("email", "")), str(data.get("phone", "")),
                    str(data.get("iban", "")), str(data.get("bic", "")), str(data.get("bank", "")),
                    str(data.get("invoice_prefix", "")), invoice_tax_note(data),
                    int(data.get("default_due_days", 14)), data.get("show_invoice_number"),
                ),
            )
        conn.commit()
    return jsonify(ok=True)


@app.post("/api/rollover")
@require_user
def api_rollover():
    data = request.get_json(silent=True) or {}
    try:
        from_year = int(data.get("from_year", date.today().year))
        to_year = int(data.get("to_year", from_year + 1))
        if not (2000 <= from_year <= 2100 and 2000 <= to_year <= 2100 and from_year != to_year):
            raise ValueError()
    except (ValueError,TypeError):
        return jsonify(error="Bitte ein gültiges anderes Jahr auswählen."),400
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute("SELECT * FROM sponsors WHERE year=? ORDER BY id", (from_year,))
            source = cur.fetchall()
            use_target = data.get("use_target_packages") is True
            if use_target and not cur.execute("SELECT 1 FROM fest_years WHERE year=?", (to_year,)).fetchone():
                return jsonify(error="Bitte zuerst die Fest- und Paketeinstellungen des Zieljahres speichern."), 409
            ensure_fest_year(conn, to_year)
            target_config = fest_config(conn, to_year)
            count = 0
            for s in source:
                cur.execute("SELECT 1 FROM sponsors WHERE year=? AND lower(company)=lower(?)", (to_year, s["company"]))
                if cur.fetchone():
                    continue
                template = target_config["packages"].get(s["package"])
                apply_template = use_target and template is not None
                amount = template["amount"] if apply_template else s["amount"]-s.get("main_surcharge",0)
                benefits = "\n".join(template["benefits"]) if apply_template else "\n".join(x for x in s["benefits"].splitlines() if not s.get("main_sponsor") or x not in MAIN_BENEFITS)
                due = (target_config["payment_due"] or None) if apply_template else None
                cur.execute(
                    """INSERT INTO sponsors(year,company,contact,phone,email,address,package,amount,status,paid,benefits,notes,due_date,updated_by)
                       VALUES (?,?,?,?,?,?,?,?,?,FALSE,?,?,?,?)""",
                    (to_year,s["company"],s["contact"],s["phone"],s["email"],s["address"],s["package"],amount,STATUSES[0],benefits,s["notes"],due,request.user["display_name"]),
                )
                new_id = cur.lastrowid
                cur.execute("UPDATE sponsors SET invoice_salutation=?,address_addition=?,salutation_mode=? WHERE id=?", (s.get("invoice_salutation",""),s.get("address_addition",""),s.get("salutation_mode","sie"),new_id))
                cur.execute("UPDATE sponsors SET early_invoice=?,payment_note=?,first_name=? WHERE id=?",(s.get("early_invoice",0),s.get("payment_note",""),s.get("first_name",""),new_id))
                cur.execute("""INSERT INTO sponsor_logos(sponsor_id,digest,filename)
                               SELECT ?,digest,filename FROM sponsor_logos WHERE sponsor_id=?""", (new_id, s["id"]))
                if cur.rowcount:
                    cur.execute("UPDATE sponsors SET logo_received=1 WHERE id=?", (new_id,))
                count += 1
        conn.commit()
    return jsonify(ok=True, count=count)


@app.get("/api/export.csv")
@require_user
def api_export():
    year = int(request.args.get("year", date.today().year))
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(SPONSOR_LIST_SQL, (year,))
            rows = cur.fetchall()
            config=fest_config(conn,year)
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(["Firma","Ansprechpartner","Telefon","E-Mail","Adresse","Paket","Betrag","Status","Bezahlt","Zahlungsdatum","Rechnungsnummer","Rechnungsdatum","Fällig am","Gegenleistungen","Notizen","Bearbeitet von","Zahlungseingang EUR","Erledigte Werbeleistungen","Logo vorhanden","Logo-Datei","Adresszusatz","Anrede","Rechnungsversand erfasst","Nachfassen","Naturalvergütung","Naturalwert EUR","Naturalbeschreibung","Hauptsponsor","Aufpreis EUR","Zahlungsart","Sponsoringanfrage versendet","Übersichtsversion"])
    for r in rows:
        writer.writerow([csv_text(r["company"]),csv_text(r["contact"]),csv_text(r["phone"]),csv_text(r["email"]),csv_text(r["address"]),csv_text(config["packages"].get(r["package"],{}).get("label",r["package"])),str(r["amount"]).replace(".",","),csv_text(r["status"]),"Ja" if r["paid"] else "Nein",r["payment_date"] or "",csv_text(r["invoice_number"]),r["invoice_date"] or "",r["due_date"] or "",csv_text(r["benefits"]),csv_text(r["notes"]),csv_text(r["updated_by"]),str(sponsor_dict(r)["received_amount"]).replace(".",","),csv_text(", ".join(sponsor_dict(r)["completed_benefits"])),"Ja" if r.get("logo_received") or r.get("logo_name") else "Nein",csv_text(r.get("logo_name") or ""),csv_text(r.get("address_addition") or ""),r.get("salutation_mode","sie"),r.get("invoice_sent_at") or "","Ja" if r.get("follow_up_needed") else "Nein","Ja" if r.get("natural") else "Nein",r.get("natural_value",0),csv_text(r.get("natural_description","")),"Ja" if r.get("main_sponsor") else "Nein",r.get("main_surcharge",0),r.get("payment_method",""),r.get("request_sent_at") or "",r.get("request_revision") or ""])
    return Response("\ufeff" + out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f'attachment; filename="sponsoren-{year}.csv"'})


def money(value):
    try:
        result = Decimal(str(value))
        if not result.is_finite() or result < 0 or result > Decimal("99999999.99"):
            raise ValueError
        return result.quantize(Decimal("0.01"))
    except (ValueError, InvalidOperation, TypeError):
        raise ValueError("Bitte einen gültigen, nicht negativen Betrag eingeben.")


def benefit_checklist(data, benefits):
    allowed = set(line.strip() for line in benefits.splitlines() if line.strip())
    items = data.get("completed_benefits", [])
    if not isinstance(items, list):
        raise ValueError("Ungültige Werbeleistungen.")
    return json.dumps(sorted({item for item in items if isinstance(item, str) and item in allowed}), ensure_ascii=False)


def donation_dict(row):
    d = dict(row)
    for key in ("amount", "received_amount"):
        d[key] = float(d[key])
    for key in ("received","thanked","cancelled"):
        d[key]=bool(d[key])
    for key in ("donation_date", "updated_at"):
        if d.get(key):
            d[key] = str(d[key])
    return d


def donation_payload(data):
    kind = str(data.get("kind", "Geldspende"))
    if kind not in ("Geldspende", "Sachspende"):
        raise ValueError("Ungültige Spendenart.")
    year = int(data.get("year", date.today().year))
    if not 2000 <= year <= 2100:
        raise ValueError("Ungültiges Spendenjahr.")
    amount = money(data.get("amount", 0))
    received = money(data.get("received_amount", 0)) if kind == "Geldspende" else Decimal(0)
    description = str(data.get("description", "")).strip()
    if kind == "Sachspende" and not description:
        raise ValueError("Bitte die Sachspende beschreiben.")
    if kind == "Geldspende" and not (amount > 0 or received > 0):
        raise ValueError("Bitte die Zusage oder den Zahlungseingang eingeben.")
    complete = (received > 0 and received >= amount) if kind == "Geldspende" else bool(data.get("received"))
    cancelled = bool(data.get("cancelled"))
    if cancelled and (received > 0 or complete):
        raise ValueError("Erhaltene Spenden können nicht storniert werden. Bitte korrigieren Sie zuerst den Eingang.")
    raw_date = data.get("donation_date")
    try:
        received_date = date.fromisoformat(raw_date) if raw_date else (date.today() if received > 0 or complete else None)
    except (ValueError, TypeError):
        raise ValueError("Ungültiges Datum.")
    return (
        year, str(data.get("donor", "")).strip(), str(data.get("contact", "")),
        str(data.get("address", "")), kind, str(data.get("purpose", "")), amount, received, complete,
        received_date, str(data.get("method", "")) if kind == "Geldspende" else "",
        description, bool(data.get("thanked")), cancelled, str(data.get("notes", "")), request.user["display_name"],
    )


@app.get("/api/donations")
@require_user
def api_donations():
    year = request.args.get("year", date.today().year, type=int)
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM donations WHERE year=? ORDER BY updated_at DESC,id DESC", (year,))
            return jsonify(donations=[donation_dict(row) for row in cur.fetchall()])


@app.post("/api/donations")
@require_user
def api_donation_create():
    try:
        values = donation_payload(request.get_json(silent=True) or {})
    except (ValueError, TypeError) as exc:
        return jsonify(error=str(exc)), 400
    with db_connect() as conn:
        ensure_fest_year(conn, values[0])
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO donations (year,donor,contact,address,kind,purpose,amount,received_amount,received,donation_date,method,description,thanked,cancelled,notes,updated_by)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", values)
            did = cur.lastrowid
    return jsonify(ok=True,id=did), 201


@app.put("/api/donations/<int:donation_id>")
@require_user
def api_donation_update(donation_id):
    try:
        values = donation_payload(request.get_json(silent=True) or {})
    except (ValueError, TypeError) as exc:
        return jsonify(error=str(exc)), 400
    with db_connect() as conn:
        ensure_fest_year(conn, values[0])
        with conn.cursor() as cur:
            cur.execute("""UPDATE donations SET year=?,donor=?,contact=?,address=?,kind=?,purpose=?,amount=?,received_amount=?,received=?,donation_date=?,method=?,description=?,thanked=?,cancelled=?,notes=?,updated_by=?,updated_at=CURRENT_TIMESTAMP WHERE id=?""", values+(donation_id,))
            if cur.rowcount != 1:
                return jsonify(error="Spende nicht gefunden"), 404
    return jsonify(ok=True)


def csv_text(value):
    # Protect spreadsheet applications from formula injection in free-form text.
    s = str(value if value is not None else "")
    return "'" + s if s.lstrip().startswith(("=", "+", "-", "@")) or s.startswith(("\t", "\r", "\n")) else s


@app.get("/api/donations.csv")
@require_user
def api_donation_export():
    year = request.args.get("year", date.today().year, type=int)
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM donations WHERE year=? ORDER BY id", (year,))
            rows = cur.fetchall()
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(["ID","Spender","Kontakt","Adresse","Art","Zweck","Zusage/Schätzwert EUR","Geldeingang EUR","Vollständig erhalten","Datum","Zahlungsart","Beschreibung","Bedankt","Storniert","Notizen","Bearbeitet von"])
    for r in rows:
        writer.writerow([r["id"],csv_text(r["donor"] or "Anonym"),csv_text(r["contact"]),csv_text(r["address"]),r["kind"],csv_text(r["purpose"]),str(r["amount"]).replace(".",","),str(r["received_amount"]).replace(".",","),"Ja" if r["received"] else "Nein",r["donation_date"] or "",csv_text(r["method"]),csv_text(r["description"]),"Ja" if r["thanked"] else "Nein","Ja" if r["cancelled"] else "Nein",csv_text(r["notes"]),csv_text(r["updated_by"])])
    return Response("\ufeff"+out.getvalue(),mimetype="text/csv",headers={"Content-Disposition":f'attachment; filename="spenden-{year}.csv"'})


def overview_info(conn,year):
    state=conn.execute("SELECT locked FROM overview_state WHERE year=?",(year,)).fetchone()
    rows=conn.execute("SELECT revision,released,created_at FROM overview_revisions WHERE year=? ORDER BY revision DESC",(year,)).fetchall()
    archive=bool(conn.execute("SELECT 1 FROM historical_overviews WHERE year=?",(year,)).fetchone())
    return {"locked":bool(state and state["locked"]),"revisions":rows,"historical_pdf":archive,"historical_offer":HISTORICAL_OFFERS.get(year)}

def config_json(config):
    return json.dumps(config,ensure_ascii=False,sort_keys=True,separators=(",",":"))

def weekday_date(value):
    dt=date.fromisoformat(value)
    return ["Montag","Dienstag","Mittwoch","Donnerstag","Freitag","Samstag","Sonntag"][dt.weekday()]+", den "+dt.strftime("%d.%m.%Y")

OVERVIEW_COPY = {
 "Festflyer": ("Direkt in allen Haushalten in Niederndorf sichtbar", "Logoplatzierung im Festflyer (DIN A4 Wickelfalz), welcher in den Haushalten in Niederndorf verteilt wird.", "60 mm", "50 mm"),
 "Bauzaunbanner Dorfzentrum": ("An zentralen Standorten im Ortsgebiet sichtbar", "Logoplatzierung auf Bauzaunbannern (3400 mm × 1730 mm) zur Festankündigung im Ortsgebiet Niederndorf.", "413 mm", "330 mm"),
 "Monitorwerbung": ("Auf digitalen Screens in der gesamten Region sichtbar", "Logoplatzierung auf der Festankündigung in Niederndorf, Erl, Ebbs und Kufstein.\nMonitorgrößen: 24 Zoll mit 1920 × 1080 px Auflösung.", "236 px", "180 px"),
 "Feuerwehrwebsite": ("Bis Jahresende als Sponsor auf unserer Website sichtbar", "Logoplatzierung im Bereich „Sponsoren und Gönner“ auf unserer Website und auf Wunsch direkt mit Verlinkung auf Ihre Unternehmensseite.", "", ""),
 "Social Media": ("Im Social-Media-Countdown zum Fest sichtbar", "Logoplatzierung und namentliche Nennung im Rahmen unseres Fest-Countdowns auf Facebook und Instagram.", "", ""),
 "Bauzaunbanner Festeingang": ("Exklusiv im Eingangsbereich des Festes sichtbar", "Logoplatzierung auf einem Bauzaunbanner direkt am Eingangsbereich des Festes.*\nAlle Besucher MÜSSEN daran vorbei.\n*Es werden keine einzelnen Transparente auf dem Festgelände aufgehängt!", "413 mm", "330 mm")
}
def overview_defaults(cfg,year=None):
    cfg.setdefault("monitor_start_date","2026-07-18" if year==2026 else "")
    cfg.setdefault("overview_headings",{})
    original_2026={
      "Festflyer":("Direkt in allen Haushalten in Niederndorf sichtbar","Logoplatzierung im Festflyer (DIN A4 Wickelfalz), welcher in 917 Haushalten in Niederndorf verteilt wird."),
      "Bauzaunbanner Dorfzentrum":("An 6 zentralen Standorten im Ortsgebiet sichtbar","Logoplatzierung auf Bauzaunbannern (3400 mm × 1730 mm) zur Festankündigung an 6 Standorten im Ortsgebiet Niederndorf.\nAufstellungsstandorte: Feuerwehrhaus Niederndorf · Thrainer Karl Niederndorf (Radunterführung) · Dorfkreuzung Niederndorf · Pension Stadler · Parkplatz Waldschwimmbad Niederndorf · Fußballplatz Niederndorf"),
      "Monitorwerbung":("Auf digitalen Screens in der gesamten Region sichtbar","Logoplatzierung auf der Festankündigung an 12 Standorten in Niederndorf, Erl, Ebbs und Kufstein. Mindestens 50.000 Ausstrahlungen.\nMonitorgrößen: 24 Zoll mit 1920 × 1080 px Auflösung.\nAusstrahlungsstandorte: Fahrschule Sappl Kufstein · Bäckerei Bichlbäck Niederndorf · Baguette Ebbs – Cafébereich · Dorfgrill Ebbs · Outdoorscreen Dorfzentrum Ebbs – Bushaltestelle · Restaurant / Bistro Kufamici Kufstein · Outdoorscreen Dorfzentrum Niederndorf · Bäckerei Bichlbäck Ebbs · Bäckerei Erler Bäck · Fitnessstudio Workout Ebbs · Erlebnis- und Freizeitpark Hallo Du Ebbs · Bäckerei Mitterer Kufstein")
    } if year==2026 else {}
    for k in cfg.get("catalog",[]):
        if k in OVERVIEW_COPY:
            cfg["overview_headings"].setdefault(k,original_2026.get(k,OVERVIEW_COPY[k])[0])
            cfg["descriptions"].setdefault(k,original_2026.get(k,OVERVIEW_COPY[k])[1])
    return cfg

def overview_pdf(year,cfg,org,layout):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Paragraph
    from reportlab.pdfgen import canvas
    from reportlab.lib.utils import ImageReader
    from reportlab.lib.enums import TA_CENTER
    W,H=A4; buf=io.BytesIO(); c=canvas.Canvas(buf,pagesize=A4,invariant=1)
    c.setTitle(f"Sponsoringübersicht {year}")
    red=colors.HexColor("#e30613")
    base=42; right=W-42; width=right-base
    def para(s,x,y,w,size=10,bold=False,color=colors.black,center=False):
        p=Paragraph(html.escape(str(s or "")).replace("\n","<br/>"),ParagraphStyle("ov",fontName="Helvetica-Bold" if bold else "Helvetica",fontSize=size,leading=size*1.23,textColor=color,alignment=TA_CENTER if center else 0))
        _,h=p.wrap(w,H);p.drawOn(c,x,H-y-h);return h
    def measure(s,w,size=10,bold=False):
        p=Paragraph(html.escape(str(s or "")).replace("\n","<br/>"),ParagraphStyle("m",fontName="Helvetica-Bold" if bold else "Helvetica",fontSize=size,leading=size*1.23))
        return p.wrap(w,H)[1]
    def img(value,x,y,w,h):
        ir=ImageReader(io.BytesIO(base64.b64decode(value.split(",",1)[1])));iw,ih=ir.getSize();scale=min(w/iw,h/ih)
        c.drawImage(ir,x,H-y-ih*scale,iw*scale,ih*scale,mask="auto")
    def header():
        if layout.get("logo"):img(layout["logo"],56,35,190,88)
        else:para(org["organization"],56,55,350,18,True,red)
    def footer():
        c.setFillColor(red);c.rect(0,0,W,30,fill=1,stroke=0)
        a=invoice_footer_address(org.get("address") or "")
        para(" · ".join(x for x in (a,org.get("phone")) if x),base,H-26,width,9,color=colors.white,center=True)
        para(org.get("email") or "",base,H-14,width,9,color=colors.white,center=True)
    def page_end():footer();c.showPage()
    def line(y):
        c.setStrokeColor(colors.HexColor("#999999"));c.setLineWidth(.55);c.line(base,H-y,right,H-y)
    def heading(k):
        return cfg.get("overview_headings",{}).get(k) or k
    catalog=list(cfg["catalog"]);ordered=[k for k in OVERVIEW_COPY if k in catalog]+[k for k in catalog if k not in OVERVIEW_COPY]
    cols=[base+281,base+358,base+435]; cw=75
    def check(cx,y):
        c.setFillColor(colors.HexColor("#279044"));c.circle(cx,H-y,6,fill=1,stroke=0)
        c.setStrokeColor(colors.white);c.setLineWidth(1.3);c.line(cx-3,H-y,cx-1,H-y-2);c.line(cx-1,H-y-2,cx+3.5,H-y+3)
    def table_head(y):
        para("Die genaue Beschreibung der folgenden Positionen\nfinden Sie auf der zweiten Seite.",base+3,y+10,270,10,True,center=True)
        for i,k in enumerate(PACKAGES):
            pkg=cfg["packages"][k];c.setFillColor(colors.HexColor(("#f6af75","#d9d9d9","#ffe45a")[i]))
            c.roundRect(cols[i],H-y-45,cw,45,6,fill=1,stroke=0)
            para(pkg.get("label",k).upper(),cols[i]+2,y+5,cw-4,10,True,center=True)
            para(invoice_euro(pkg["amount"]),cols[i]+2,y+26,cw-4,11,True,center=True)
        return y+45
    header()
    title="Sponsoringübersicht - "+invoice_event_name(cfg["event_name"],year)
    if cfg.get("start_date"):title+=" am "+weekday_date(cfg["start_date"])+"."
    y=156; y+=para(title,base,y,width,12,True)+10
    y+=para("Liebe Unterstützer, liebe Unterstützerinnen der Feuerwehr Niederndorf,",base,y,width,10.5)+9
    y+=para(f"mit großer Vorfreude blicken wir auf das Feuerwehrfest {year}, eine Veranstaltung, die ohne die wertvolle Unterstützung unserer regionalen Partner und Partnerinnen in dieser Form nicht möglich wäre. Jahr für Jahr leisten Sie mit Ihrem Engagement einen wichtigen Beitrag zur Stärkung unserer Gemeinschaft, dafür möchten wir uns herzlich bedanken.",base,y,width,10.5)+8
    y+=para("Auch heuer bieten wir Ihnen wieder die Möglichkeit, Ihr Unternehmen im Rahmen unseres Festes zu präsentieren und gleichzeitig ein sichtbares Zeichen für Regionalität, Zusammenhalt und das Ehrenamt zu setzen.",base,y,width,10.5)+12
    y=table_head(max(306,y))
    for ix,k in enumerate(ordered,1):
        h=max(43,measure(f"{ix}. {heading(k)}",272,10)+15)
        if y+h>686:page_end();header();y=table_head(146)
        line(y);para(f"{ix}. {heading(k)}",base+2,y+(h-measure(heading(k),272,10))/2,272,10)
        for i,p in enumerate(PACKAGES):
            if k in cfg["packages"][p]["benefits"]:check(cols[i]+cw/2,y+h/2)
        y+=h
    line(y);y+=9
    if cfg.get("main_enabled",True):
        y+=para("Zusatz Hauptsponsor · "+invoice_euro(cfg.get("main_surcharge",200))+" – Festplakat und Titelseite des Festflyers",base,y,width,10,True)+5
    info=["Wir freuen uns über jede Form der Unterstützung.","Bei Fragen bin ich gerne erreichbar."]
    if cfg.get("sponsor_deadline"):info.append("Rückmeldung bis "+weekday_date(cfg["sponsor_deadline"]))
    info.append(cfg.get("contact") or "\n".join(x for x in (layout.get("editor_name"),org.get("email"),org.get("phone")) if x))
    info.extend(cfg[k] for k in ("event_notes","sponsoring_notes") if cfg.get(k))
    for s in info:
        h=measure(s,width,10)
        if h>635:raise ValueError("Text zu lang für die Sponsoringübersicht. Bitte verkürzen oder fertiges PDF hochladen.")
        if y+h>799:page_end();header();y=145
        y+=para(s,base,y,width,10)+4
    page_end()
    header();y=146
    for i,k in enumerate(ordered,1):
        spec=OVERVIEW_COPY.get(k,("","","","")); picture=cfg.get("illustrations",{}).get(k)
        diagram=bool(spec[2]);desc=cfg.get("descriptions",{}).get(k,"")
        if k=="Monitorwerbung" and cfg.get("monitor_start_date") and cfg.get("start_date"):
            desc+=f"\nZeitraum: {invoice_date_de(cfg['monitor_start_date'])} – {invoice_date_de(cfg['start_date'])}"
        w=width-105 if picture or diagram else width
        h=measure(f"{i}. {heading(k)}",w,11,True)+measure(desc,w,10)+18
        h=max(h,100 if picture or diagram else 53)
        if h>645:raise ValueError("Leistungsbeschreibung zu lang für eine Seite. Bitte verkürzen oder fertiges PDF hochladen.")
        if y+h>799:page_end();header();y=146
        title_h=para(f"{i}. {heading(k)}",base,y,w,11,True,red)
        para(desc,base,y+title_h+5,w,10)
        if picture:img(picture,right-90,y+4,88,min(100,h-12))
        elif diagram:
            x=right-73; top=y+16; bh=55
            c.setStrokeColor(colors.black);c.setLineWidth(.75);c.rect(x,H-top-bh,65,bh,fill=0,stroke=1)
            para(spec[2],x,top-12,65,8,center=True)
            para("IHR\nLOGO",x,top+15,65,11,True,center=True)
            c.saveState();c.translate(x-6,H-top-bh/2);c.rotate(90);c.setFont("Helvetica",8);c.drawCentredString(0,0,spec[3]);c.restoreState()
        y+=h;line(y);y+=10
    footer();c.save();return buf.getvalue()

@app.post("/api/fest/<int:year>/overview/upload")
@require_user
def api_overview_upload(year):
    if request.user["role"]!="admin":return jsonify(error="Nur Administratoren."),403
    try:
        valid_year(year)
        f=request.files.get("pdf")
        if not f:raise ValueError("Bitte eine PDF-Datei auswählen.")
        data=f.read(LOGO_MAX_BYTES+1)
        if not data.startswith(b"%PDF-") or len(data)>LOGO_MAX_BYTES:raise ValueError("PDF maximal 10 MB.")
        from pypdf import PdfReader,PdfWriter
        reader=PdfReader(io.BytesIO(data))
        if reader.is_encrypted or not 1<=len(reader.pages)<=20:raise ValueError("Ungeschütztes PDF mit 1–20 Seiten erforderlich.")
        writer=PdfWriter()
        for p in reader.pages:
            writer.add_page(p,excluded_keys=["/Annots","/AA"])
        out=io.BytesIO();writer.write(out)
        with db_connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if overview_info(conn,year)["locked"]:return jsonify(error="Bereits freigegeben."),409
            revision=conn.execute("SELECT COALESCE(MAX(revision),0)+1 AS n FROM overview_revisions WHERE year=?",(year,)).fetchone()["n"]
            conn.execute("INSERT INTO overview_revisions(year,revision,pdf,config) VALUES(?,?,?,?)",(year,revision,out.getvalue(),config_json(fest_config(conn,year))))
        return jsonify(ok=True,revision=revision)
    except ValueError as exc:return jsonify(error=str(exc)),400
    except Exception:return jsonify(error="PDF konnte nicht gelesen werden."),400

def pdf_response(content,filename,attachment=False):
    return Response(content,mimetype="application/pdf",headers={"Content-Disposition":("attachment" if attachment else "inline")+"; filename*=UTF-8''"+quote(filename,safe="")})

@app.get("/api/brand-logo")
@require_user
def api_brand_logo():
    with db_connect() as conn: logo=get_invoice_layout(conn).get("logo")
    if not logo:return Response(status=404)
    return Response(base64.b64decode(logo.split(",",1)[1]),mimetype=logo.split(";",1)[0].split(":",1)[1])

@app.post("/api/fest/<int:year>/overview")
@require_user
def api_overview_generate(year):
    if request.user["role"]!="admin":return jsonify(error="Nur Administratoren können Übersichten erzeugen."),403
    try:year=valid_year(year)
    except ValueError as exc:return jsonify(error=str(exc)),400
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if overview_info(conn,year)["locked"]:return jsonify(error="Bereits freigegeben."),409
        cfg=fest_config(conn,year)
        if not cfg["start_date"] or not cfg["sponsor_deadline"]:return jsonify(error="Bitte Festbeginn und Rückmeldefrist speichern."),400
        org=conn.execute("SELECT * FROM app_settings WHERE id=1").fetchone()
        try:pdf=overview_pdf(year,cfg,org,get_invoice_layout(conn))
        except ValueError as exc:return jsonify(error=str(exc)),400
        except Exception:return jsonify(error="PDF konnte nicht erzeugt werden. Bitte Bilddateien und PDF-Abhängigkeiten prüfen."),503
        revision=conn.execute("SELECT COALESCE(MAX(revision),0)+1 AS n FROM overview_revisions WHERE year=?",(year,)).fetchone()["n"]
        conn.execute("INSERT INTO overview_revisions(year,revision,pdf,config) VALUES (?,?,?,?)",(year,revision,pdf,config_json(cfg)))
    return jsonify(ok=True,revision=revision)

@app.get("/api/fest/<int:year>/overview/<int:revision>.pdf")
@require_user
def api_overview_pdf(year,revision):
    with db_connect() as conn:row=conn.execute("SELECT pdf FROM overview_revisions WHERE year=? AND revision=?",(year,revision)).fetchone()
    if not row:return jsonify(error="Übersicht nicht gefunden."),404
    return pdf_response(row["pdf"],f"Sponsoringübersicht FFNDF {year} – Version {revision}.pdf")

@app.post("/api/fest/<int:year>/overview/release")
@require_user
def api_overview_release(year):
    if request.user["role"]!="admin":return jsonify(error="Nur Administratoren können freigeben."),403
    revision=(request.get_json(silent=True) or {}).get("revision")
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if overview_info(conn,year)["locked"]:return jsonify(error="Bereits freigegeben."),409
        row=conn.execute("SELECT * FROM overview_revisions WHERE year=? AND revision=? AND released=0",(year,revision)).fetchone()
        if not row or row["config"]!=config_json(fest_config(conn,year)):return jsonify(error="Festdaten wurden geändert. Bitte eine neue Vorschau erzeugen."),409
        conn.execute("UPDATE overview_revisions SET released=1 WHERE year=? AND revision=?",(year,revision))
        conn.execute("INSERT INTO overview_state(year,locked) VALUES (?,1) ON CONFLICT(year) DO UPDATE SET locked=1",(year,))
        return jsonify(ok=True,overview=overview_info(conn,year))

@app.post("/api/fest/<int:year>/overview/revise")
@require_user
def api_overview_revise(year):
    if request.user["role"]!="admin":return jsonify(error="Nur Administratoren können Revisionen beginnen."),403
    with db_connect() as conn:
        conn.execute("UPDATE overview_state SET locked=0 WHERE year=?",(year,))
    return jsonify(ok=True)

def fire_document_pdf(org,layout,recipient,day,subject,greeting,intro,headers,rows,widths,
                      total_label="",total_value="",bank_reference="",due_date="",qr=None,
                      bank_note="",show_bank=False,bank_ready=True,details=(),draft=False):
    """Common A4 letterhead, recipient/contact blocks, table, signature and footer.
    Use extracted artwork instead of the fixed-position sponsoring background
    because incident/receipt contents and page count vary."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.enums import TA_LEFT,TA_RIGHT,TA_CENTER
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import SimpleDocTemplate,Paragraph,Spacer,Table,TableStyle,Image,KeepTogether
    W,H=A4;left=58.4;right=W-56;body_w=right-left
    normal,bold="Helvetica","Helvetica-Bold"
    for folder in (Path("/usr/share/fonts/truetype/crosextra"),Path("/usr/share/fonts/truetype/carlito"),Path("/usr/share/fonts/truetype/artifacts/carlito")):
        try:
            regular=next((x for x in folder.glob("*.ttf") if "regular" in x.name.lower()),None)
            heavy=next((x for x in folder.glob("*.ttf") if "bold" in x.name.lower() and "italic" not in x.name.lower()),None)
            if regular and heavy:
                pdfmetrics.registerFont(TTFont("FFNDfCarlito",str(regular)))
                pdfmetrics.registerFont(TTFont("FFNDfCarlito-Bold",str(heavy)))
                pdfmetrics.registerFontFamily("FFNDfCarlito",normal="FFNDfCarlito",bold="FFNDfCarlito-Bold")
                normal,bold="FFNDfCarlito","FFNDfCarlito-Bold";break
        except (OSError,ValueError):pass
    def esc(s):return html.escape(str(s or ""),quote=False).replace("\n","<br/>")
    def para(s,size=10.5,weight=False,align=TA_LEFT,markup=False):
        return Paragraph(s if markup else esc(s),ParagraphStyle("fire",fontName=bold if weight else normal,fontSize=size,leading=size*1.25,alignment=align,splitLongWords=True))
    def picture(key,w,h):
        im=Image(io.BytesIO(base64.b64decode(layout[key].split(",",1)[1])),width=w,height=h,kind="proportional");im.hAlign="LEFT";return im
    flat=[("VALIGN",(0,0),(-1,-1),"TOP"),("LEFTPADDING",(0,0),(-1,-1),0),("RIGHTPADDING",(0,0),(-1,-1),0),("TOPPADDING",(0,0),(-1,-1),0),("BOTTOMPADDING",(0,0),(-1,-1),0)]
    flow=[]
    if layout.get("logo"):flow.append(picture("logo",206.9,82))
    else:flow.append(para(org["organization"],19,True))
    address_list=[str(x) for x in recipient if x]
    recipient_p=para("\n".join(address_list),11,True)
    commander=layout.get("commander_name","")
    command=para("<b>"+esc(layout.get("commander_title") or "KOMMANDANT")+"<br/>"+esc(commander)+"</b>",9,markup=True)
    contacts=[command,Spacer(1,10)]
    for label,key in (("Tel:","commander_phone"),("Email:","commander_email"),("Bearbeiter:","editor_name")):
        if layout.get(key):
            contacts.append(para("<b>"+label+"</b>  "+esc(layout[key]),9,markup=True))
    flow.extend([Spacer(1,18),Table([[recipient_p,contacts]],colWidths=[body_w*.55,body_w*.45],style=flat),Spacer(1,21)])
    flow.append(para((layout.get("place") or "Niederndorf")+", am "+invoice_date_de(day),11,align=TA_RIGHT))
    if draft:flow.extend([Spacer(1,3),para("ENTWURF · noch nicht freigegeben",10,True)])
    flow.extend([Spacer(1,5),para("<b>Betreff:</b>  "+esc(subject),11,markup=True),Spacer(1,13),para(greeting,11),Spacer(1,11),para(intro,11)])
    for detail in details:
        if detail:flow.extend([Spacer(1,3),para(detail,9.5)])
    flow.append(Spacer(1,17))
    colwidths=[body_w*x for x in widths]
    data=[[para(x,10,True,TA_RIGHT if i==len(headers)-1 or (len(headers)==6 and i in (3,4)) else TA_LEFT) for i,x in enumerate(headers)]]
    for row in rows:
        data.append([para(x,9.6,False,TA_RIGHT if i==len(row)-1 or (len(row)==6 and i in (3,4)) else TA_LEFT) for i,x in enumerate(row)])
    flow.append(Table(data,colWidths=colwidths,repeatRows=1,splitByRow=1,splitInRow=1,
                 style=[("VALIGN",(0,0),(-1,-1),"TOP"),("LINEBELOW",(0,0),(-1,0),.7,colors.black),
                        ("TOPPADDING",(0,0),(-1,-1),5),("BOTTOMPADDING",(0,0),(-1,-1),5),
                        ("LEFTPADDING",(0,0),(-1,-1),3),("RIGHTPADDING",(0,0),(-1,-1),3)]))
    if total_label:
        flow.extend([Spacer(1,14),Table([["",para(total_label,11,True,TA_RIGHT),para(total_value,11,True,TA_RIGHT)]],
        colWidths=[body_w*.35,body_w*.4,body_w*.25],style=flat+[("LINEBELOW",(1,0),(-1,0),.8,colors.black,1,None,None,2,1.3)])])
    sign=[Spacer(1,16)]
    if not draft and layout.get("use_signature") and layout.get("signature"):sign.append(picture("signature",139.1,50.2))
    sign.append(para(commander or org["organization"],11,True))
    flow.append(KeepTogether(sign))
    if show_bank:
        bank_width=body_w-(85 if qr else 0)
        if bank_ready:
            head=para("<b>Bankdaten:</b><br/>"+esc(layout.get("account_holder") or org["organization"]),10,markup=True)
            bank=Table([[head,""],[para("<b>IBAN:</b> "+esc(org.get("iban")),10,markup=True),para("<b>BIC:</b> "+esc(org.get("bic")),10,markup=True)],
                [para("<b>Verwendungszweck:</b> "+esc(bank_reference),10,markup=True),para("<b>Fällig am:</b> "+esc(invoice_date_de(due_date)),10,markup=True) if due_date else ""]],
                colWidths=[bank_width*.60,bank_width*.40],style=flat+[("SPAN",(0,0),(1,0)),("RIGHTPADDING",(0,1),(0,2),8)])
            bank=Table([[bank,qr]],colWidths=[bank_width,85],style=flat) if qr else bank
        else:bank=para("Raiffeisenkonto noch nicht eingerichtet. Keine Zahlungsdaten im Entwurf.",10,True)
        flow.extend([Spacer(1,15),KeepTogether([bank])])
    if bank_note:flow.extend([Spacer(1,5),para(bank_note,9)])
    footer1=" – ".join(x for x in (invoice_footer_address(org.get("address")),("Tel "+org["phone"]) if org.get("phone") else "") if x)
    footer2=" · ".join(x for x in (("e-mail: "+org["email"]) if org.get("email") else "",("web: "+layout["website"]) if layout.get("website") else "") if x)
    def footer(c,doc):
        y=25
        for line in (footer2,footer1):
            if line:
                fp=para(line,9,align=TA_CENTER);_,h=fp.wrap(body_w,1000);fp.drawOn(c,left,y);y+=h
        if doc.page>1:
            c.setFont(normal,8);c.drawRightString(right,13,str(doc.page))
    buf=io.BytesIO()
    SimpleDocTemplate(buf,pagesize=A4,leftMargin=left-6,rightMargin=W-right-6,topMargin=51,bottomMargin=65,title=subject,author=str(org["organization"]),invariant=1).build(flow,onFirstPage=footer,onLaterPages=footer)
    return buf.getvalue()

def formatted_recipient(name,contact,address,addition=""):
    address=str(address or "").replace("\r\n","\n").replace("\r","\n")
    if "\n" not in address:address=address.replace(", ","\n")
    return [name,contact,addition,address]

def receipt_pdf(s,org,layout):
    received=invoice_euro(sponsor_dict(s)["received_amount"])
    method={"bar":"Barzahlung","ueberweisung":"Überweisung"}.get(s.get("payment_method"),"nicht angegeben")
    return fire_document_pdf(org,layout,formatted_recipient(s["company"],s.get("contact"),s.get("address"),s.get("address_addition")),
        s.get("payment_date"),"Zahlungsbestätigung Sponsoring Feuerwehrfest "+str(s["year"]),invoice_greeting(s),
        "wir bestätigen den Erhalt der nachstehenden Unterstützung und bedanken uns herzlich.",
        ["Leistung","Zahlungseingang","Betrag"],[["Sponsoring Feuerwehrfest "+str(s["year"]),invoice_date_de(s["payment_date"])+" · "+method,received]],
        [.41,.34,.25],"Erhaltener Betrag:",received)

def donation_receipt_pdf(d,org,layout):
    if d.get("cancelled") or not d.get("donation_date") or (d["kind"]=="Geldspende" and money(d["received_amount"])<=0) or (d["kind"]=="Sachspende" and not d.get("received")):
        raise ValueError("Bitte zuerst den tatsächlichen Spendeneingang samt Datum erfassen.")
    day=d["donation_date"];cash=d["kind"]=="Geldspende"
    text=d.get("purpose") or "Unterstützung der Feuerwehr"
    if cash:
        amount=invoice_euro(d["received_amount"]);headers=["Spendenart / Zweck","Eingang","Betrag"]
        rows=[["Geldspende · "+text,invoice_date_de(day)+(" · "+d["method"] if d.get("method") else ""),amount]]
    else:
        amount="";headers=["Spendenart / Zweck","Sachspende","Eingang"]
        rows=[["Sachspende · "+text,d["description"],invoice_date_de(day)]]
    return fire_document_pdf(org,layout,formatted_recipient(d.get("donor") or "Anonymer Spender",d.get("contact"),d.get("address")),
        day,"Empfangsbestätigung Spende "+str(d["year"]),invoice_greeting(d),
        "wir bestätigen den Erhalt der nachstehenden Spende und bedanken uns herzlich für die Unterstützung.",
        headers,rows,[.38,.37,.25],"Erhaltener Betrag:" if cash else "",amount)

@app.get("/api/donations/<int:donation_id>/receipt.pdf")
@require_user
def api_donation_receipt(donation_id):
    with db_connect() as conn:
        d=conn.execute("SELECT * FROM donations WHERE id=?",(donation_id,)).fetchone()
        if not d:return jsonify(error="Spende nicht gefunden."),404
        org=conn.execute("SELECT * FROM app_settings WHERE id=1").fetchone()
        try:content=donation_receipt_pdf(d,org,get_invoice_layout(conn))
        except ValueError as exc:return jsonify(error=str(exc)),409
        except Exception:return jsonify(error="PDF konnte nicht erstellt werden. Bitte Rechnungsvorlage und PDF-Abhängigkeiten prüfen."),503
        donor=re.sub(r'[<>:"/\\|?*\x00-\x1f]',"-",d.get("donor") or "Spende").strip(" .")[:140]
        return pdf_response(content,f"{d['donation_date']} Spendenbestätigung FFNDF {d['year']} - {donor}.pdf")


def extra_document(conn,sid,kind):
    s=conn.execute("SELECT * FROM sponsors WHERE id=?",(sid,)).fetchone()
    if not s:raise LookupError("Sponsor nicht gefunden.")
    org=conn.execute("SELECT * FROM app_settings WHERE id=1").fetchone()
    layout=get_invoice_layout(conn);cfg=mail_settings(conn);rev=None
    informal=s.get("salutation_mode")=="du" and bool((s.get("contact") or "").strip())
    greeting=invoice_greeting(s)
    if informal and not s.get("invoice_salutation"):greeting=greeting.replace("Hallo ","Servus ",1)
    if kind=="request":
        if not overview_info(conn,s["year"])["locked"]:raise ValueError("Sponsoringübersicht zuerst freigeben.")
        row=conn.execute("SELECT * FROM overview_revisions WHERE year=? AND released=1 ORDER BY revision DESC LIMIT 1",(s["year"],)).fetchone()
        if not row:raise ValueError("Keine freigegebene Sponsoringübersicht.")
        fest=json.loads(row["config"]);content=row["pdf"];rev=row["revision"]
        filename=f"Sponsoringübersicht FFNDF {s['year']} – Version {rev}.pdf"
        subject="Sponsoringanfrage – "+invoice_event_name(fest["event_name"],s["year"])
        text="ein Jahr ist vorbei und das heißt, die Feuerwehr Niederndorf veranstaltet wieder ihren beliebten Festabend.\nDabei hoffen wir wieder auf Unterstützung unserer Sponsoren.\n\nIm Anhang darf ich die Sponsoringübersicht übermitteln.\nAus organisatorischen Gründen bitte ich um eine kurze Rückmeldung bis spätestens "+weekday_date(fest["sponsor_deadline"])+".\n\nVielen Dank im Voraus."
    elif kind=="receipt":
        if sponsor_dict(s)["received_amount"]<=0 or not s.get("payment_date"):raise ValueError("Bitte zuerst tatsächlichen Zahlungseingang speichern.")
        content=receipt_pdf(s,org,layout)
        filename=invoice_filename({**s,"invoice_date":s["payment_date"]},org).replace("Rechnung Sponsoring","Zahlungsbestätigung Sponsoring",1)
        subject=f"Zahlungsbestätigung Sponsoring FFNDF {s['year']}"
        text="vielen Dank für "+("deine" if informal else "Ihre")+" Unterstützung. Im Anhang übermittle ich die Zahlungsbestätigung."
    elif kind in ("followup","reminder1","reminder2"):
        plan=sponsor_plan(conn,s["year"]);fest=fest_config(conn,s["year"])
        if not plan_mail_eligible(s,kind,plan,fest):raise ValueError("Für diesen Sponsor ist diese Erinnerung nicht fällig.")
        log=conn.execute("SELECT state FROM sponsor_plan_mail WHERE sponsor_id=? AND kind=?",(sid,kind)).fetchone()
        if log:raise ValueError("Diese Erinnerung wurde bereits versendet oder muss geprüft werden.")
        content=None;filename=""
        event=invoice_event_name(fest["event_name"],s["year"])
        if kind=="followup":
            subject="Kurze Rückfrage – "+event
            text=("ich wollte kurz nachfragen, ob du uns heuer wieder beim Feuerwehrfest unterstützen möchtest. Ich freue mich über deine Rückmeldung!" if informal else "ich möchte kurz nachfragen, ob Sie uns heuer beim Feuerwehrfest wieder unterstützen möchten. Ich freue mich über Ihre Rückmeldung.")
        else:
            subject="Zahlungserinnerung Sponsoring – "+event
            msg="bei unserer Sponsoringrechnung ist noch ein Betrag von "+invoice_euro(open_cash(s))+" offen. Der letzte Zahlungstermin ist der "+invoice_date_de(plan["cutoff"])+"."
            text=msg+"\n\n"+("Bitte überweise den offenen Betrag bis dahin, damit wir deine Werbeleistungen berücksichtigen können. Vielen Dank!" if informal else "Bitte überweisen Sie den offenen Betrag bis dahin, damit wir Ihre Werbeleistungen berücksichtigen können. Vielen Dank!")
    else:raise LookupError("Dokument nicht gefunden.")
    draft={"recipient":s.get("email") or "","subject":subject,"body":greeting+"\n\n"+text+"\n\nSchöne Grüße\n"+(cfg["signature"] or "\n".join(x for x in (layout.get("editor_name"),org.get("organization"),org.get("address"),org.get("email"),org.get("phone")) if x)),"filename":filename,"configured":mail_ready(cfg),"sender":cfg["sender"],"revision":rev}
    return s,org,cfg,content,draft

@app.get("/api/sponsors/<int:sid>/document/<kind>.pdf")
@require_user
def api_extra_doc_pdf(sid,kind):
    try:
        with db_connect() as conn:s,org,cfg,content,draft=extra_document(conn,sid,kind)
        if not content:return jsonify(error="Dieses E-Mail hat keinen PDF-Anhang."),404
        return pdf_response(content,draft["filename"],True)
    except LookupError as exc:return jsonify(error=str(exc)),404
    except ValueError as exc:return jsonify(error=str(exc)),409

@app.get("/api/sponsors/<int:sid>/document/<kind>-mail")
@require_user
def api_extra_doc_draft(sid,kind):
    try:
        with db_connect() as conn:s,org,cfg,content,draft=extra_document(conn,sid,kind)
        return jsonify(draft=draft)
    except LookupError as exc:return jsonify(error=str(exc)),404
    except ValueError as exc:return jsonify(error=str(exc)),409

@app.post("/api/sponsors/<int:sid>/document/<kind>-mail")
@require_user
def api_extra_doc_send(sid,kind):
    data=request.get_json(silent=True) or {}
    try:
        recipient=valid_mail_address(data.get("recipient",""));subject=data.get("subject","");body=data.get("body","")
        if not isinstance(subject,str) or not subject.strip() or len(subject)>300 or "\r" in subject or "\n" in subject or not isinstance(body,str) or not body.strip() or len(body)>18000:raise ValueError("Betreff oder Nachricht ungültig.")
        with db_connect() as conn:s,org,cfg,content,draft=extra_document(conn,sid,kind)
        if kind=="request" and data.get("revision")!=draft["revision"]:raise ValueError("Neue Revision. Bitte Entwurf erneut öffnen.")
        if not mail_ready(cfg):raise ValueError("Bitte SMTP einrichten.")
        message=EmailMessage();message["From"]=Address(cfg["sender_name"] or org["organization"],addr_spec=cfg["sender"]);message["To"]=recipient;message["Subject"]=subject.strip();message.set_content(body)
        if content:message.add_attachment(content,maintype="application",subtype="pdf",filename=draft["filename"])
    except LookupError as exc:return jsonify(error=str(exc)),404
    except ValueError as exc:return jsonify(error=str(exc)),400
    guarded=kind in ("followup","reminder1","reminder2") or (kind=="request" and data.get("plan_batch") is True)
    if guarded:
        with db_connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current=conn.execute("SELECT * FROM sponsors WHERE id=?",(sid,)).fetchone()
            if not current or not plan_mail_eligible(current,kind,sponsor_plan(conn,current["year"]),fest_config(conn,current["year"])):
                return jsonify(error="Versand ist nicht mehr fällig."),409
            try:conn.execute("INSERT INTO sponsor_plan_mail VALUES (?,?,?,?)",(sid,kind,"pending",datetime.now(timezone.utc).isoformat()))
            except sqlite3.IntegrityError:return jsonify(error="Versand bereits erfolgt oder in Prüfung."),409
    try:
        context=ssl.create_default_context()
        smtp=smtplib.SMTP_SSL(cfg["host"],cfg["port"],timeout=20,context=context) if cfg["security"]=="ssl" else smtplib.SMTP(cfg["host"],cfg["port"],timeout=20)
        with smtp as server:
            if cfg["security"]=="starttls":
                server.ehlo();server.starttls(context=context);server.ehlo()
            server.login(cfg["username"],cfg["password"])
            if server.send_message(message):raise smtplib.SMTPException("Recipient refused")
    except (OSError,smtplib.SMTPException,ValueError):
        if guarded:
            with db_connect() as conn:conn.execute("UPDATE sponsor_plan_mail SET state='uncertain' WHERE sponsor_id=? AND kind=?",(sid,kind))
        return jsonify(error="Versand nicht bestätigt. Postfach prüfen, bevor erneut gesendet wird."),502
    try:
        with db_connect() as conn:
            stamp=datetime.now(timezone.utc).isoformat()
            if guarded:conn.execute("UPDATE sponsor_plan_mail SET state='sent',stamped=? WHERE sponsor_id=? AND kind=?",(stamp,sid,kind))
            if kind=="request":
                conn.execute("INSERT INTO overview_mail_log(sponsor_id,year,revision,recipient,sent_at) VALUES (?,?,?,?,?)",(sid,s["year"],draft["revision"],recipient,stamp))
                conn.execute("UPDATE sponsors SET request_sent_at=?,request_revision=?,status=CASE WHEN status='Noch nicht angefragt' THEN 'Angefragt' ELSE status END WHERE id=?",(stamp,draft["revision"],sid))
            elif kind=="receipt":
                conn.execute("UPDATE sponsors SET receipt_done=1 WHERE id=? AND received_amount=? AND payment_date=?",(sid,s["received_amount"],s["payment_date"]))
    except sqlite3.Error:return jsonify(ok=True,warning="E-Mail angenommen, Status konnte nicht gespeichert werden. Bitte manuell vermerken.")
    return jsonify(ok=True)

@app.post("/api/sponsors/<int:sid>/plan-mail-resolve")
@require_user
def api_plan_mail_resolve(sid):
    data=request.get_json(silent=True) or {};kind=data.get("kind");sent=data.get("sent")
    if kind not in PLAN_MAIL or not isinstance(sent,bool):return jsonify(error="Ungültige Eingabe."),400
    with db_connect() as conn:
        row=conn.execute("SELECT * FROM sponsor_plan_mail WHERE sponsor_id=? AND kind=?",(sid,kind)).fetchone()
        if not row or row["state"] not in ("pending","uncertain"):return jsonify(error="Keine offene Versandprüfung."),409
        if row["state"]=="pending":
            try:
                if datetime.now(timezone.utc)-datetime.fromisoformat(row["stamped"])<timedelta(minutes=2):return jsonify(error="Versand läuft möglicherweise noch. Bitte warten."),409
            except ValueError:return jsonify(error="Versandstatus ungültig."),409
        if sent:
            conn.execute("UPDATE sponsor_plan_mail SET state='sent' WHERE sponsor_id=? AND kind=?",(sid,kind))
            if kind=="request":conn.execute("UPDATE sponsors SET request_sent_at=?,status=CASE WHEN status='Noch nicht angefragt' THEN 'Angefragt' ELSE status END WHERE id=?",(row["stamped"],sid))
        else:conn.execute("DELETE FROM sponsor_plan_mail WHERE sponsor_id=? AND kind=?",(sid,kind))
    return jsonify(ok=True)

@app.post("/api/sponsors/<int:sid>/receipt-done")
@require_user
def api_receipt_done(sid):
    with db_connect() as conn:
        row=conn.execute("SELECT payment_method FROM sponsors WHERE id=?",(sid,)).fetchone()
        if not row or row["payment_method"]!="bar":return jsonify(error="Keine offene Barzahlungsaufgabe."),409
        conn.execute("UPDATE sponsors SET receipt_done=1 WHERE id=?",(sid,))
    return jsonify(ok=True)

def archive_invoice(s,org,content):
    if not s.get("id") or not s.get("invoice_number"):return
    # Compare visible document content by PDF bytes; invariant ReportLab output avoids repeat downloads.
    with db_connect() as conn:
        conn.execute("INSERT OR IGNORE INTO invoice_archive(sponsor_id,year,filename,pdf,digest) VALUES (?,?,?,?,?)",(s["id"],s["year"],invoice_filename(s,org),content,hashlib.sha256(content).hexdigest()))

@app.get("/api/invoices.zip")
@require_user
def api_invoice_zip():
    if request.user["role"]!="admin":return jsonify(error="Nur Administratoren können Rechnungen exportieren."),403
    try:year=valid_year(request.args.get("year"))
    except ValueError as exc:return jsonify(error=str(exc)),400
    buf=io.BytesIO()
    with db_connect() as conn,zipfile.ZipFile(buf,"w",zipfile.ZIP_DEFLATED) as z:
        records=conn.execute("SELECT * FROM invoice_archive WHERE year=? ORDER BY id",(year,)).fetchall()
        archived=set();names=set()
        for row in records:
            name=row["filename"];path="Archivierte PDFs/"+name
            if path in names:path="Archivierte PDFs/"+name[:-4]+f" – Archiv {row['id']}.pdf"
            names.add(path);z.writestr(path,row["pdf"]);archived.add(row["sponsor_id"])
        org=conn.execute("SELECT * FROM app_settings WHERE id=1").fetchone();layout=get_invoice_layout(conn);fest=fest_config(conn,year)
        failed=[]
        for s in conn.execute("SELECT * FROM sponsors WHERE year=? AND invoice_number!=''",(year,)):
            if s["id"] in archived:continue
            try:z.writestr("Nachträglich erzeugt/"+str(s["id"])+" - "+invoice_filename(s,org),invoice_pdf(s,org,layout,fest))
            except Exception:failed.append(s["company"])
        z.writestr("HINWEIS.txt","Archivierte PDFs wurden ab Version 2.4.0 gespeichert. Nachträglich erzeugte Dateien stammen aus dem aktuellen Datenstand und sind keine historischen Originale.\nNicht exportierbar: "+(", ".join(failed) or "keine"))
    return Response(buf.getvalue(),mimetype="application/zip",headers={"Content-Disposition":f'attachment; filename="FFNDF-Rechnungen-{year}.zip"'})


# Code | title | rate | daily flat (when present) | billing mode.
TARIFF_DATA = """1.01|Personalaufwand|34.40||hour
1.02|Brandsicherheitswachdienst – Personal|34.40||hour
1.03|Kommissionsdienst Feuerwehrorgane|34.40||hour
1.04|Sachverständigentätigkeit Feuerwehrorgane|112.50||hour
2.01|Fahrzeug bis 3,5 t (MTF, MZF, KRF-S)|67.70|338.50|hour
2.02|Fahrzeug bis 5,5 t (VF, LAST, LKW, KLF)|96.50|482.50|hour
2.03|Fahrzeug bis 7,5 t (LF, LFB, HLF)|113.70|568.50|hour
2.04|Fahrzeug bis 16 t (TLF, HLF, LFB-A)|129.80|649.00|hour
2.05|Fahrzeug bis 18 t (TLF, RLF, HLF)|145.80|729.00|hour
2.06|Wechselladefahrzeug ohne Kran|145.80|729.00|hour
2.07|Drehleiter DL 18 / DL 25|170.00|850.00|hour
2.08|Drehleiter DL 30, Teleskopmast, Gelenkbühne|255.00|1275.00|hour
2.09|WLA-SST / WLA-Deko mit WLF, Gefahrgutfahrzeug|288.30|1441.50|hour
2.10|Öleinsatzfahrzeug|132.10|660.50|hour
2.11|Atemschutz-, Atemluft-, Tauchfahrzeug|243.50|1217.50|hour
2.12|ULF, GTLF, HLF 4|210.20|1051.00|hour
2.13|Rüstfahrzeug ohne Kran, LKW mit Kran bis 100 kNm|158.50|792.50|hour
2.14|SRF-K, LKW/WLF mit Kran über 100 bis 300 kNm|193.00|965.00|hour
2.15|LKW mit Kran über 300 kNm|257.30|1286.50|hour
2.16|Kranfahrzeug über 300 kN Hubkraft|321.70|1608.50|hour
2.17|Telelader/Teleskoplader inkl. Anbaugeräte|113.70|568.50|hour
2.18|Anhänger bis 750 kg Nutzlast|18.30|91.50|hour
2.19|Anhänger 750–3.500 kg Nutzlast|55.10|275.50|hour
2.20|LKW-Anhänger über 3.500 kg Nutzlast|80.40|402.00|hour
2.21|Wechselladeaufbau Atemluft|138.90|694.50|hour
2.22|Wechselladeaufbau SRF/Rüst|92.90|464.50|hour
2.23|Wechselladeaufbau sonstiger Aufbau|16.00|80.00|hour
2.24|Wechselladeaufbau Einsatzleitung, Versorgung, Sanitätsdienst, Sanitär|62.00|310.00|hour
2.25|Wechselladeaufbau Schlauch, Tank, Bergung|30.90|154.50|hour
3.01|Trockenlöschgerät P50 (Mittel nach D)|17.20|86.00|hour
3.02|Trockenlöschgerät TroLA 250 (Mittel nach D)|22.90|114.50|hour
3.03|Wasserführende Armaturen, Schläuche, Zubehör je Stück||12.50|daily
3.04|Heumess-Sonde||14.80|daily
3.05|Fahrbare Schiebeleiter, nicht hydraulisch|35.50|177.50|hour
3.06|Tragbare Leiter, Strickleiter, Rettungsplattform|11.40|57.00|hour
4.01|Handgeführte Elektro-/Akku-Werkzeuge|22.90|114.50|hour
4.02|Hochleistungslüfter, Tauchpumpe unter 1000 l/min, Wassersauger, Motorkettensäge, Ölumfüllpumpe, Benzin-Trennschleifer, Leichtschaumgerät, Hochdruckreiniger|30.90|154.50|hour
4.03|Tauchpumpe 1000–2000 l/min, Auspumpaggregat/Tragkraftspritze bis 1000 l/min, Stromerzeuger bis 5 kVA, Kompressor für Steinbohrgerät|41.20|206.00|hour
4.04|Tauchpumpe über 2000 l/min, Auspumpaggregat/Tragkraftspritze über 1000 l/min, Stromerzeuger 5–12 kVA|55.10|275.50|hour
4.05|Stromerzeuger 12–20 kVA|67.70|338.50|hour
4.06|Stromerzeuger 21–50 kVA|80.40|402.00|hour
4.07|Stromerzeuger 51–150 kVA|92.90|464.50|hour
4.08|Stromerzeuger über 150 kVA|117.10|585.50|hour
4.09|Akku-/Hydraulik-Rettungssatz ohne Stromversorgung|28.70|143.50|hour
4.10|Auspumpaggregat über 5.000 l/min|115.90|579.50|hour
5.01|Atemmaske ohne Reinigung (Filter nach D)||18.30|daily
5.02|Saug-/Druckschlauchgerät ohne Pressluft, ohne Maskenreinigung||34.40|daily
5.03|Pressluftatmer, Sauerstoffschutz-/Wiederbelebungs-/Sauerstoffbehandlungsgerät ohne Füllung|29.70|148.50|hour
5.04|Flaschenfüllung 0,4–0,6 l / 200 bar|3.40||unit
5.05|Flaschenfüllung 1–2 l / 200 bar|4.50||unit
5.06|Flaschenfüllung 4 l / 200 bar|5.70||unit
5.07|Flaschenfüllung 7 l / 200 bar|10.30||unit
5.08|Flaschenfüllung 10 l / 200 bar|11.40||unit
5.09|Flaschenfüllung 12 l / 200 bar|12.50||unit
5.10|Flaschenfüllung 15 l / 200 bar|14.80||unit
5.11|Flaschenfüllung 6–7 l / 300 bar|12.50||unit
5.12|Flaschenfüllung 50 l / 200 bar|47.00||unit
5.13|Flaschenfüllung 50 l / 300 bar|68.90||unit
5.14|Sauerstoffflasche|||manual
6.01|Feldküche|||manual
6.02|Zelt bis 10 Personen||50.50|daily
6.03|Zelt über 10 Personen||70.00|daily
6.04|Wärmebildkamera|41.20|206.00|hour
6.05|Schnelleinsatzzelt (ggf. beheizt)|62.00|310.00|hour
7.01|Hitzeschutzanzug|20.60|103.00|hour
7.02|Hitzeschutzhandschuhe/-haube||27.50|daily
7.03|Schutzbekleidung Stufe 1, Reinigung § 5|||manual
7.04|Schutzstufe 2, Teilschutz / leichter Kontaminationsschutz|41.20|206.00|hour
7.04-H|Schutzstufe 2, leichter Hitzeschutz (thermische Strahlung)|||manual
7.05|Schutzstufe 3, Vollschutz / schwerer Kontaminationsschutz|106.80|534.00|hour
7.05-H|Schutzstufe 3, schwerer Hitzeschutz (Flammen)|||manual
8.01|Arbeitsboot|67.70|338.50|hour
8.02|K-Boot|67.70|338.50|hour
8.03|Motorzille|41.20|206.00|hour
8.04|Motorboot, Feuerwehrrettungsboot|64.20|321.00|hour
8.05|Schlauch-/Kunststoff-/Flachwasserboot ohne Motor|16.00|80.00|hour
8.06|Schlauch-/Kunststoff-/Begleitboot Tauchen mit Motor|41.20|206.00|hour
8.07|Holzzille ohne Motor|14.80|74.00|hour
8.08|Kunststoffzille ohne Motor|16.00|80.00|hour
8.09|Unterwasserkamera ohne Boot|80.40|402.00|hour
8.10|Unterwasserschneidegerät|47.00|235.00|hour
9.01|Abdeckplane 4 × 6 m, 0,5 mm||24.00|daily
9.02|PVC-Plane 4 × 10 m||27.50|daily
9.03|Auffangbehälter 1000 l|14.80|74.00|hour
9.04|Auffangbehälter 2000 l|27.50|137.50|hour
9.05|Auffangbehälter 3000 l faltbar mit Gerüst|37.80|189.00|hour
9.06|Auffangbehälter 5000 l Kunststoff|37.80|189.00|hour
9.07|Auffangbehälter Edelstahl 300 l|14.80|74.00|hour
9.08|Edelstahlbehälter rund mit Deckel|40.20|201.00|hour
9.09|Eimer Edelstahl 10 l||12.50|daily
9.10|Kanister 50 l stapelbar||12.50|daily
9.11|Kunststoffwanne 50 l|7.90|39.50|hour
9.12|Kunststoffwanne 220 l|12.50|62.50|hour
9.13|Ölfass bis 200 l|7.90|39.50|hour
9.14|Behälter 220 l|12.50|62.50|hour
9.15|Falttank 3000 l im Packsack|37.80|189.00|hour
9.16|Falttank 3000 l geschlossen im Packsack|57.40|287.00|hour
9.17|Auffangrinne Edelstahl vierteilig|10.30|51.50|hour
9.18|Auffangtrichter Edelstahl 40 × 40|10.30|51.50|hour
9.19|Kastenrinne Edelstahl|10.30|51.50|hour
9.20|Trichter Edelstahl Ø 250 mm||12.50|daily
9.21|Explosimeter/Gasspürgerät (Prüfröhrchen nach D)||53.90|daily
9.22|Übrige Messgeräte je Gerät||80.40|daily
9.23|Strahlenmessgerät|22.90|114.50|hour
9.24|B-Druckschlauch 20 m antistatisch||25.20|daily
9.25|C-Druckschlauch 15 m antistatisch||25.20|daily
9.26|PVC Saug-/Druckschlauch DN 50, 10 m||25.20|daily
9.27|Saug-/Druckschlauch säurefest DN 32, 10 m||47.00|daily
9.28|Ölsperren inkl. Zubehör je 10 m||153.90|daily
9.29|Dichtkissensatz|53.90|269.50|hour
9.30|Fasspumpe Flux explosionsgeschützt mit Zubehör|37.80|189.00|hour
9.31|Handmembranpumpe Edelstahl|24.00|120.00|hour
9.32|Handumfüllpumpe|20.60|103.00|hour
9.33|Säure-Tauchpumpe EEx 400 V mit Motorschutz|60.80|304.00|hour
9.34|Schlauchquetschpumpe, EEx Umfüllpumpe|60.80|304.00|hour
9.35|Öl-/Wassersauger mit Zubehör|40.20|201.00|hour
10.01|Türöffnung nach Aufwand, Mindestbetrag|114.90||minimum
10.02|Freimachen Verkehrsweg nach Aufwand|||manual
10.03|Anschleppen Kraftfahrzeug, Mindestbetrag|76.90||minimum
10.04|Brandsicherheitswache TLF ohne Mannschaft je 12 Stunden||266.50|daily
10.05|Personenbefreiung Aufzug bis 30 Minuten, darüber nach Aufwand|229.80||lift
10.06|Wassertransport TLF bis 2000 l mit Fahrer je Fahrt|78.00||option
10.07|Wassertransport TLF über 2000–4000 l mit Fahrer je Fahrt|105.60||option
10.08|Wassertransport TLF über 4000–10000 l mit Fahrer je Fahrt|137.80||option
10.09|Wassertransport TLF über 10000 l mit Fahrer je Fahrt|153.90||option
10.10|Tauchausrüstung Trockenanzug je Tauchgang und Taucher|172.30||unit
10.11|Tauchausrüstung Nassanzug je Tauchgang|126.40||unit
10.12|Hebeballon inkl. Zubehör|270.00||unit
11.01|Brandmeldeanlage Anschluss EN 54-21 Typ 1 pro Monat|119.40||month
11.02|Brandmeldeanlage Anschluss EN 54-21 Typ 2 pro Monat|105.60||month
11.03|Dauerhafte Aktivierung/Deaktivierung eines Anschlusses je Fall|63.20||unit
11.04|Brandmelder-Fehl-/Täuschungsalarm nach Aufwand, Mindestbetrag|448.10||minimum
11.05|Von Personen weitergeleitete Fehl-/Täuschungsalarme von Home-Rauchmeldern|57.40||unit
11.06|Ohne gesetzliches Erfordernis automatisch weitergeleitete Fehl-/Täuschungsalarme|486.00||unit
11.07|Vidieren Brandschutzpläne: Grundbetrag + je Blatt|5.70|22.30|sheets
D.1|Kraftstoffe, Öle, Reinigungsmittel zum Tagespreis|||material
D.2|Pölzmaterial zum Tagespreis|||material
D.3|Atemschutzmaterial zum Tagespreis|||material
D.4|Sonstiges Verbrauchsmaterial zum Tagespreis|||material
§5|Außergewöhnliche Reinigung und Wiederinstandsetzung|||manual
§6|Sonstige vergleichbare Leistung (begründeter Aufwand)|||manual"""
def default_tariff():
    result=[]
    for raw in TARIFF_DATA.splitlines():
        code,name,rate,flat,mode=raw.split("|")
        cat=code.split(".")[0]
        group="D" if cat=="D" else "B" if cat=="10" else "C" if cat=="11" else "A" if cat.isdigit() else "Sonstige"
        period=12 if cat in ("2","4") or code=="10.04" else 24
        result.append(dict(code=code,name=name,rate=rate,flat=flat,mode=mode,period=period,group=group))
    return result

# 2.5.1 – Einsatzverrechnung: tariff versions and invoice snapshots are separate
# from the sponsorship tables. All calculations are server-side Decimal amounts.
def init_finance(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS tariff_versions(
      id INTEGER PRIMARY KEY, effective TEXT NOT NULL, title TEXT NOT NULL,
      source TEXT NOT NULL, catalogue TEXT NOT NULL, approved INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS incident_bills(
      id INTEGER PRIMARY KEY, year INTEGER NOT NULL, incident_date TEXT NOT NULL,
      tariff_id INTEGER NOT NULL REFERENCES tariff_versions(id),
      payload TEXT NOT NULL, total NUMERIC NOT NULL DEFAULT 0,
      status TEXT NOT NULL DEFAULT 'Entwurf', received NUMERIC NOT NULL DEFAULT 0,
      payment_date TEXT, invoice_number TEXT UNIQUE, invoice_date TEXT,
      due_date TEXT, pdf BLOB, filename TEXT, sent_at TEXT, sent_to TEXT,
      updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS incident_year_idx ON incident_bills(year);
    """)
    if not conn.execute("SELECT id FROM tariff_versions LIMIT 1").fetchone():
        conn.execute("INSERT INTO tariff_versions(effective,title,source,catalogue) VALUES(?,?,?,?)",
            ("2026-01-01","ÖBFV Tarifordnung 2023 – Fassung 01.01.2026",
             "ÖBFV Tarifordnung 2023, valorisiert am 16.10.2025; vom Anwender bereitgestellte Tarifordnung_2026.pdf",
             config_json(default_tariff())))

def tariff_for_date(conn, day):
    return conn.execute("SELECT * FROM tariff_versions WHERE effective<=? ORDER BY effective DESC,id DESC LIMIT 1",(day,)).fetchone()

def tariff_public(row):
    return {**{k:v for k,v in row.items() if k!="catalogue"}, "items":json.loads(row["catalogue"])}

def strict_day(value, label="Datum"):
    if not isinstance(value,str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}",value):
        raise ValueError(f"{label} bitte eingeben.")
    day=date.fromisoformat(value)
    valid_year(day.year)
    return day.isoformat()

def field_text(data,key,limit,required=False):
    v=data.get(key,"")
    if not isinstance(v,str) or len(v)>limit or (required and not v.strip()):
        raise ValueError(f"Feld {key} fehlt oder ist zu lang.")
    return v.strip()

def decimal_qty(value,integer=False,maxval=100000):
    try:
        v=Decimal(str(value))
        if not v.is_finite() or v<=0 or v>maxval or (integer and v!=v.to_integral_value()) or v!=v.quantize(Decimal("0.001")):raise ValueError
        return v
    except (ValueError,TypeError,InvalidOperation):
        raise ValueError("Bitte eine gültige positive Menge eingeben.")

def tariff_line(item,raw):
    """Bill elapsed minutes, not clock-rounded start/end values. First hour full;
    thereafter started half-hours. Daily periods are 12h or 24h per §4."""
    if not isinstance(raw,dict):raise ValueError("Ungültige Tarifposition.")
    code=item["code"];mode=item["mode"]
    qty=decimal_qty(raw.get("quantity",1),integer=mode!="material")
    rate=money(item["rate"]) if item["rate"]!="" else Decimal(0)
    flat=money(item["flat"]) if item["flat"]!="" else Decimal(0)
    duration=0;daily=0;manual=False
    notes=field_text(raw,"note",500)
    unit=field_text(raw,"unit",40) or ("Stück" if mode!="material" else "Einheit")
    included=raw.get("included") is True
    standby=raw.get("standby") is True
    loan=raw.get("loan") is True
    cost=Decimal(0)
    reason=""
    if mode in ("hour","daily","lift"):
        duration=int(decimal_qty(raw.get("minutes",0),integer=True,maxval=525600))
    if mode in ("hour","daily"):
        if mode=="daily":
            daily=(duration+item["period"]*60-1)//(item["period"]*60)
            cost=flat*daily
            reason=f"{qty:g} × {daily} Pauschale(n) à {invoice_euro(flat)} / {item['period']} h"
        else:
            blocks,rest=divmod(duration,item["period"]*60) if flat else (0,duration)
            daily=blocks+(1 if flat and rest>240 else 0)
            billed_minutes=0 if flat and rest>240 else (0 if not rest else 60 if rest<=60 else 60+((rest-60+29)//30)*30)
            hour=Decimal(billed_minutes)/60
            cost=flat*daily+rate*hour
            reason=f"{qty:g} × "+(" + ".join(x for x in (f"{daily} Pauschale(n) à {invoice_euro(flat)}" if daily else "",f"{hour:g} h à {invoice_euro(rate)}" if hour else "") if x))
        cost*=qty
    elif mode in ("manual","minimum","material","option","lift"):
        manual=mode in ("manual","minimum","material") or (mode=="option" and raw.get("actual_cost") is True) or (mode=="lift" and duration>30)
        if manual:
            if "manual_rate" not in raw or raw.get("manual_rate") in ("",None):raise ValueError("Tatsächlichen Aufwand bzw. Tagespreis eintragen.")
            manual_rate=money(raw["manual_rate"])
            if not notes:raise ValueError("Bitte Aufwand/Tagespreis nachvollziehbar erläutern.")
            unit_rate=max(rate,manual_rate) if mode=="minimum" else manual_rate
            cost=qty*unit_rate;reason=f"{qty:g} × {invoice_euro(unit_rate)} – Aufwand/Tagespreis"
            if mode=="minimum":reason+=" (Mindesttarif "+invoice_euro(rate)+")"
        else:
            cost=qty*rate;reason=f"{qty:g} × {invoice_euro(rate)} – Pauschale"
    elif mode=="sheets":
        cost=flat+qty*rate;reason=f"Grundbetrag {invoice_euro(flat)} + {qty:g} Blatt × {invoice_euro(rate)}"
    else:
        cost=qty*rate;reason=f"{qty:g} × {invoice_euro(rate)}"
        if mode=="month":reason+=" pro Monat"
    if standby:
        if not code.startswith("2."):raise ValueError("60-%-Bereitstellung nur für Fahrzeuge/Anhänger (Tarif 2).")
        cost*=Decimal("0.60");reason+=" · Bereitstellung 60 %"
    if included:
        if item["group"]!="A" or code.startswith(("1.","2.")):raise ValueError("Beladeplan-Abzug nur bei Gerätepositionen.")
        cost=Decimal(0);reason+=" · im Fahrzeugtarif enthalten (§ 4 Abs. 6)"
    if loan:
        if item["group"]!="A" or code.startswith("1.") or mode not in ("hour","daily"):raise ValueError("Neuwertgrenze nur für beigestellte Geräte/Ausrüstung.")
        if not raw.get("replacement_value"):raise ValueError("Bei unbeschädigt rückgestellter Beistellung Neuwert eintragen.")
        cap=money(raw["replacement_value"])*qty/2
        if cost>cap:cost=cap;reason+=" · halber Neuwert"
    cost=money(cost)
    return dict(code=code,name=item["name"],quantity=str(qty),minutes=duration,unit=unit,rate=item["rate"],flat=item["flat"],
        note=notes,standby=standby,included=included,loan=loan,replacement_value=str(raw.get("replacement_value","")),
        actual_cost=raw.get("actual_cost") is True,manual_rate=str(raw.get("manual_rate","")),
        basis=reason,amount=str(cost))

def incident_payload(conn,raw):
    if not isinstance(raw,dict):raise ValueError("Ungültige Einsatzdaten.")
    day=strict_day(raw.get("incident_date"),"Einsatzdatum")
    tariff=tariff_for_date(conn,day)
    if not tariff:raise ValueError("Für dieses Einsatzdatum ist noch keine Tarifversion hinterlegt.")
    p={k:field_text(raw,k,n,k in ("incident_number","description")) for k,n in
       (("incident_number",100),("location",500),("description",3000),("recipient",250),("contact",250),
        ("address",500),("email",254),("insurance",250),("reference",150),("legal_reason",1000))}
    if p["email"]:valid_mail_address(p["email"])
    p.update(incident_date=day,chargeable=raw.get("chargeable","unreviewed"),reviewed=raw.get("reviewed") is True)
    if p["chargeable"] not in ("unreviewed","yes","no"):raise ValueError("Kostenpflicht bitte prüfen.")
    lines=raw.get("lines",[])
    if not isinstance(lines,list) or len(lines)>150:raise ValueError("Maximal 150 Tarifpositionen.")
    items={x["code"]:x for x in json.loads(tariff["catalogue"])}
    result=[]
    for line in lines:
        if not isinstance(line,dict) or line.get("code") not in items:raise ValueError("Unbekannte Tarifposition.")
        result.append(tariff_line(items[line["code"]],line))
    if any(x["included"] for x in result) and not any(x["code"].startswith("2.") and Decimal(x["amount"])>0 for x in result):
        raise ValueError("Für im Fahrzeugtarif enthaltene Geräte bitte auch die Fahrzeugposition erfassen.")
    total=money(sum((Decimal(x["amount"]) for x in result),Decimal(0)))
    if p["chargeable"]=="no":total=Decimal("0.00")
    p.update(lines=result,tariff_title=tariff["title"],tariff_effective=tariff["effective"],total=str(total))
    return p,tariff

@app.get("/api/tariffs")
@require_user
def api_tariffs():
    try:day=strict_day(request.args.get("date",date.today().isoformat()))
    except ValueError as exc:return jsonify(error=str(exc)),400
    with db_connect() as conn:
        row=tariff_for_date(conn,day)
        versions=conn.execute("SELECT id,effective,title,source,approved FROM tariff_versions ORDER BY effective DESC,id DESC").fetchall()
    return jsonify(tariff=tariff_public(row) if row else None,versions=versions)

@app.post("/api/tariffs/<int:tid>/approve")
@require_user
def api_tariff_approve(tid):
    if request.user["role"]!="admin":return jsonify(error="Nur Administratoren."),403
    if (request.get_json(silent=True) or {}).get("confirmed") is not True:
        return jsonify(error="Örtliche Gültigkeit bestätigen."),400
    with db_connect() as conn:
        if not conn.execute("UPDATE tariff_versions SET approved=1 WHERE id=?",(tid,)).rowcount:return jsonify(error="Tarif nicht vorhanden."),404
    return jsonify(ok=True)

@app.post("/api/tariffs")
@require_user
def api_tariff_create():
    if request.user["role"]!="admin":return jsonify(error="Nur Administratoren."),403
    try:
        data=request.get_json(silent=True) or {}
        day=strict_day(data.get("effective"),"Gültig ab");title=field_text(data,"title",200,True);source=field_text(data,"source",500,True)
        updates=data.get("items")
        if not isinstance(updates,list):raise ValueError("Tarifpositionen fehlen.")
        with db_connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            base=conn.execute("SELECT catalogue FROM tariff_versions WHERE id=?",(int(data.get("base_id",0)),)).fetchone()
            if not base:raise ValueError("Basisversion fehlt.")
            items=json.loads(base["catalogue"])
            changes={x["code"]:x for x in updates if isinstance(x,dict) and isinstance(x.get("code"),str)}
            if len(changes)!=len(items) or set(changes)!={x["code"] for x in items}:raise ValueError("Bitte alle Tarifpositionen übernehmen.")
            for item in items:
                x=changes[item["code"]]
                for key in ("rate","flat"):
                    # Changing a billing rule requires a reviewed software update, not just changing prices.
                    if item[key]!="":item[key]=str(money(x.get(key)))
                    elif x.get(key) not in ("",None):raise ValueError("Neue Abrechnungseinheit benötigt eine Prüfung.")
            cur=conn.execute("INSERT INTO tariff_versions(effective,title,source,catalogue) VALUES(?,?,?,?)",(day,title,source,config_json(items)))
            tid=cur.lastrowid
    except (ValueError,TypeError,AttributeError,KeyError) as exc:return jsonify(error=str(exc)),400
    return jsonify(ok=True,id=tid)

def incident_safe(row):
    return {**{k:v for k,v in row.items() if k not in ("pdf","payload")},
            "payload":json.loads(row["payload"]), "total":float(row["total"]),"received":float(row["received"]),
            "open":max(0,float(money(row["total"])-money(row["received"])))}

@app.get("/api/incidents")
@require_user
def api_incidents():
    try:year=valid_year(request.args.get("year",date.today().year))
    except ValueError as exc:return jsonify(error=str(exc)),400
    with db_connect() as conn:
        rows=conn.execute("SELECT * FROM incident_bills WHERE year=? ORDER BY incident_date DESC,id DESC",(year,)).fetchall()
    return jsonify(incidents=[incident_safe(x) for x in rows])

@app.post("/api/incidents/calculate")
@require_user
def api_incident_calc():
    try:
        with db_connect() as conn:p,t=incident_payload(conn,request.get_json(silent=True) or {})
        return jsonify(payload=p,tariff=tariff_public(t))
    except (ValueError,TypeError,InvalidOperation) as exc:return jsonify(error=str(exc)),400

@app.post("/api/incidents/line-preview")
@require_user
def api_incident_line_preview():
    try:
        raw=request.get_json(silent=True) or {}
        if not isinstance(raw,dict):raise ValueError("Ungültige Einsatzdaten.")
        day=strict_day(raw.get("incident_date"),"Einsatzdatum")
        line=raw.get("line")
        if not isinstance(line,dict):raise ValueError("Ungültige Tarifposition.")
        with db_connect() as conn:
            tariff=tariff_for_date(conn,day)
            if not tariff:raise ValueError("Keine Tarifversion vorhanden.")
            item=next((x for x in json.loads(tariff["catalogue"]) if x["code"]==line.get("code")),None)
            if not item:raise ValueError("Unbekannte Tarifposition.")
            return jsonify(line=tariff_line(item,line))
    except (ValueError,TypeError,InvalidOperation) as exc:return jsonify(error=str(exc)),400

@app.post("/api/incidents")
@app.put("/api/incidents/<int:iid>")
@require_user
def api_incident_save(iid=None):
    try:
        with db_connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            p,t=incident_payload(conn,request.get_json(silent=True) or {})
            year=date.fromisoformat(p["incident_date"]).year
            if iid:
                old=conn.execute("SELECT status FROM incident_bills WHERE id=?",(iid,)).fetchone()
                if not old:return jsonify(error="Einsatz nicht gefunden."),404
                if old["status"]!="Entwurf":return jsonify(error="Freigegebene Abrechnung ist unveränderlich."),409
                conn.execute("UPDATE incident_bills SET year=?,incident_date=?,tariff_id=?,payload=?,total=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (year,p["incident_date"],t["id"],config_json(p),p["total"],iid))
            else:
                iid=conn.execute("INSERT INTO incident_bills(year,incident_date,tariff_id,payload,total) VALUES(?,?,?,?,?)",
                    (year,p["incident_date"],t["id"],config_json(p),p["total"])).lastrowid
        return jsonify(ok=True,id=iid)
    except (ValueError,TypeError,InvalidOperation) as exc:return jsonify(error=str(exc)),400

@app.delete("/api/incidents/<int:iid>")
@require_user
def api_incident_delete(iid):
    with db_connect() as conn:
        if conn.execute("DELETE FROM incident_bills WHERE id=? AND status='Entwurf'",(iid,)).rowcount!=1:return jsonify(error="Nur Entwürfe können gelöscht werden."),409
    return jsonify(ok=True)

def incident_filename(row,p):
    recipient=re.sub(r'[<>:"/\\|?*\x00-\x1f]',"-",p["recipient"] or p["incident_number"]).strip(" .")[:100]
    return f"{row['invoice_date']} Einsatzverrechnung FFNDF {row['invoice_number']} - {recipient}.pdf"

def incident_payment_context(row,p,org,layout):
    bank,letter=raika_context(org,layout)
    reference="Einsatz "+" ".join(p["incident_number"].split())
    s={"amount":row["total"],"received_amount":row.get("received",0),"year":row["year"]}
    return s,bank,{**letter,"payment_reference_literal":reference},reference

def incident_pdf(row,p,org,layout):
    s,bank,letter,reference=incident_payment_context(row,p,org,layout)
    ready=raika_valid(org,layout)
    draft=not bool(row.get("invoice_number"))
    qr=payment_qr(s,bank,letter) if ready and not draft else None
    rows=[]
    for i,x in enumerate(p["lines"],1):
        qty=Decimal(x["quantity"]);subtotal=money(x["amount"])
        unit_amount=money(subtotal/qty)
        # When the tariff has a base fee or rounding, retain the exact basis
        # and do not imply an inaccurate quantity times unit price.
        effective=invoice_euro(unit_amount) if unit_amount*qty==subtotal and not x["basis"].startswith("Grundbetrag") else "s. Zusatzinfo"
        rows.append([str(i),x["code"]+" · "+x["name"],x["basis"]+("\n"+x["note"] if x.get("note") else ""),format(qty.normalize(),"f").replace(".",","),effective,invoice_euro(subtotal)])
    details=[f"Einsatz {p['incident_number']} vom {invoice_date_de(p['incident_date'])}"+(" · "+p["location"] if p.get("location") else ""),
             p["description"]," · ".join(x for x in (p["insurance"],p["reference"]) if x),p["tariff_title"]+" · "+p["legal_reason"]]
    if row.get("invoice_number") and org.get("show_invoice_number"):details.insert(0,"Rechnungsnummer: "+row["invoice_number"])
    return fire_document_pdf(bank,letter,formatted_recipient(p["recipient"],p["contact"],p["address"]),row.get("invoice_date") or date.today().isoformat(),
        "Einsatzverrechnung – "+p["incident_number"],invoice_greeting(p),
        "wir erlauben uns, für den nachstehenden Einsatz gemäß der angegebenen Tarifordnung folgende Leistungen zu verrechnen.",
        ["Pos.","Beschreibung","Zusatzinfo","Anzahl","à","Zwischensumme"],rows,[.055,.255,.265,.075,.15,.20],
        "Gesamtsumme:",invoice_euro(row["total"]),bank_reference=reference,due_date=row.get("due_date"),qr=qr,
        bank_note="Gemäß § 7 der angewendeten Tarifordnung wird keine Umsatzsteuer ausgewiesen.",show_bank=True,bank_ready=ready,details=details,draft=draft)


@app.post("/api/incidents/<int:iid>/issue")
@require_user
def api_incident_issue(iid):
    if request.user["role"]!="admin":return jsonify(error="Nur Administratoren können Einsatzabrechnungen freigeben."),403
    if (request.get_json(silent=True) or {}).get("confirmed") is not True:return jsonify(error="Freigabe ausdrücklich bestätigen."),400
    try:
        with db_connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row=conn.execute("SELECT * FROM incident_bills WHERE id=?",(iid,)).fetchone()
            if not row:return jsonify(error="Nicht gefunden."),404
            if row["status"]!="Entwurf":return jsonify(error="Bereits freigegeben."),409
            p=json.loads(row["payload"]);tariff=conn.execute("SELECT * FROM tariff_versions WHERE id=?",(row["tariff_id"],)).fetchone()
            if not p["reviewed"] or not p["legal_reason"] or p["chargeable"]=="unreviewed":
                return jsonify(error="Kostenpflicht, Tarifgrundlage und Positionen zuerst prüfen."),400
            if p["chargeable"]=="no":
                conn.execute("UPDATE incident_bills SET status='Kostenfrei',total=0 WHERE id=?",(iid,))
                return jsonify(ok=True)
            if not tariff["approved"]:return jsonify(error="Tarifversion zuerst unter Einstellungen auf örtliche Gültigkeit prüfen und bestätigen."),409
            if not p["recipient"] or not p["address"] or money(row["total"])<=0:return jsonify(error="Empfänger, Adresse und positiver Rechnungsbetrag erforderlich."),400
            org=conn.execute("SELECT * FROM app_settings WHERE id=1").fetchone()
            layout=get_invoice_layout(conn)
            if not raika_valid(org,layout):
                return jsonify(error="Bitte ein gültiges separates Raiffeisenkonto unter Einstellungen → Organisation & Rechnungen hinterlegen (IBAN und BIC)."),400
            today=date.today();prefix=f"E-{today.year}-"
            seq=conn.execute("SELECT COALESCE(MAX(CAST(SUBSTR(invoice_number,8) AS INTEGER)),0)+1 AS n FROM incident_bills WHERE invoice_number LIKE ?",(prefix+"%",)).fetchone()["n"]
            row.update(invoice_number=prefix+f"{seq:04d}",invoice_date=today.isoformat(),due_date=(today+timedelta(days=int(org.get("default_due_days") or 14))).isoformat())
            pdf=incident_pdf(row,p,org,layout);filename=incident_filename(row,p)
            conn.execute("UPDATE incident_bills SET status='Rechnung erstellt',invoice_number=?,invoice_date=?,due_date=?,pdf=?,filename=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (row["invoice_number"],row["invoice_date"],row["due_date"],pdf,filename,iid))
        return jsonify(ok=True)
    except (ValueError,TypeError,InvalidOperation) as exc:return jsonify(error=str(exc)),400
    except Exception:return jsonify(error="PDF konnte nicht erstellt werden. Bitte Rechnungsvorlage und PDF-Abhängigkeiten prüfen."),503

def incident_preview_content(iid):
    with db_connect() as conn:
        row=conn.execute("SELECT * FROM incident_bills WHERE id=?",(iid,)).fetchone()
        if not row:return None,None,("Nicht gefunden.",404)
        if row["pdf"]:return row["pdf"],row["filename"],None
        if row["status"]!="Entwurf":return None,None,("Keine Rechnung vorhanden.",409)
        p=json.loads(row["payload"])
        if p["chargeable"]!="yes":return None,None,("Nur kostenpflichtige Einsätze haben eine Rechnungsvorschau.",409)
        org=conn.execute("SELECT * FROM app_settings WHERE id=1").fetchone()
        try:pdf=incident_pdf(row,p,org,get_invoice_layout(conn))
        except Exception:return None,None,("PDF-Vorschau konnte nicht erzeugt werden.",503)
        return pdf,"ENTWURF Einsatzverrechnung.pdf",None

@app.get("/api/incidents/<int:iid>/invoice.pdf")
@require_user
def api_incident_pdf(iid):
    content,filename,error=incident_preview_content(iid)
    if error:return jsonify(error=error[0]),error[1]
    return pdf_response(content,filename,request.args.get("download")=="1")

@app.get("/api/incidents/<int:iid>/invoice-preview/<int:page_number>")
@require_user
def api_incident_invoice_preview(iid,page_number):
    if not invoice_preview_available():
        return jsonify(error="Ganzseitenvorschau benötigt Poppler und die PDF-Pakete."),503
    content,filename,error=incident_preview_content(iid)
    if error:return jsonify(error=error[0]),error[1]
    try:image,count=invoice_page_image(content,page_number)
    except IndexError:return jsonify(error="Seite nicht vorhanden."),404
    except Exception:return jsonify(error="Ganzseitenvorschau konnte nicht erstellt werden."),500
    return Response(image,mimetype="image/jpeg",headers={"X-FFNDF-Page-Count":str(count),"Cache-Control":"no-store"})

@app.post("/api/incidents/<int:iid>/payment")
@require_user
def api_incident_payment(iid):
    try:
        data=request.get_json(silent=True) or {};received=money(data.get("received"))
        day=strict_day(data.get("payment_date"),"Zahlungsdatum") if received else None
        with db_connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row=conn.execute("SELECT * FROM incident_bills WHERE id=?",(iid,)).fetchone()
            if not row or not row["pdf"]:return jsonify(error="Zuerst Rechnung freigeben."),409
            if received>money(row["total"]):return jsonify(error="Zahlung darf Rechnungsbetrag nicht überschreiten."),400
            status="Bezahlt" if received==money(row["total"]) else "Teilzahlung" if received else "Rechnung versendet" if row["sent_at"] else "Rechnung erstellt"
            conn.execute("UPDATE incident_bills SET received=?,payment_date=?,status=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",(str(received),day,status,iid))
        return jsonify(ok=True)
    except ValueError as exc:return jsonify(error=str(exc)),400

def incident_mail_data(conn,iid):
    row=conn.execute("SELECT * FROM incident_bills WHERE id=?",(iid,)).fetchone()
    if not row or not row["pdf"]:raise ValueError("Zuerst Rechnung freigeben.")
    p=json.loads(row["payload"]);org=conn.execute("SELECT * FROM app_settings WHERE id=1").fetchone();cfg=mail_settings(conn);layout=get_invoice_layout(conn)
    sig=cfg["signature"] or "\n".join(x for x in (layout.get("editor_name"),org["organization"],org.get("email"),org.get("phone")) if x)
    draft=dict(recipient=p["email"],subject=f"Einsatzverrechnung {row['invoice_number']} – {p['incident_number']}",
        body=invoice_greeting({"contact":p["contact"]})+"\n\nim Anhang übermittle ich die Einsatzverrechnung zum Einsatz "+p["incident_number"]+" vom "+invoice_date_de(p["incident_date"])+".\n\nMit freundlichen Grüßen\n"+sig,
        configured=mail_ready(cfg),sender=cfg["sender"],filename=row["filename"])
    return row,org,cfg,draft

@app.get("/api/incidents/<int:iid>/invoice-mail")
@require_user
def api_incident_mail_draft(iid):
    try:
        with db_connect() as conn:row,org,cfg,draft=incident_mail_data(conn,iid)
        return jsonify(draft=draft)
    except ValueError as exc:return jsonify(error=str(exc)),409

@app.post("/api/incidents/<int:iid>/invoice-mail")
@require_user
def api_incident_mail(iid):
    try:
        data=request.get_json(silent=True) or {}
        recipient=valid_mail_address(data.get("recipient"));subject=field_text(data,"subject",250,True);body=field_text(data,"body",18000,True)
        if "\r" in subject or "\n" in subject:raise ValueError("Ungültiger Betreff.")
        with db_connect() as conn:row,org,cfg,draft=incident_mail_data(conn,iid)
        if not mail_ready(cfg):raise ValueError("SMTP zuerst einrichten.")
        message=EmailMessage();message["From"]=Address(cfg["sender_name"] or org["organization"],addr_spec=cfg["sender"])
        message["To"]=recipient;message["Subject"]=subject;message.set_content(body)
        message.add_attachment(row["pdf"],maintype="application",subtype="pdf",filename=row["filename"])
    except (ValueError,TypeError) as exc:return jsonify(error=str(exc)),400
    try:
        context=ssl.create_default_context()
        smtp=smtplib.SMTP_SSL(cfg["host"],cfg["port"],timeout=20,context=context) if cfg["security"]=="ssl" else smtplib.SMTP(cfg["host"],cfg["port"],timeout=20)
        with smtp as server:
            if cfg["security"]=="starttls":server.ehlo();server.starttls(context=context);server.ehlo()
            server.login(cfg["username"],cfg["password"])
            if server.send_message(message):raise smtplib.SMTPException("Recipient refused")
    except (OSError,smtplib.SMTPException,ValueError):return jsonify(error="Versand nicht bestätigt. Postfach prüfen, bevor erneut gesendet wird."),502
    try:
        with db_connect() as conn:conn.execute("UPDATE incident_bills SET sent_at=?,sent_to=?,status=CASE WHEN received=0 THEN 'Rechnung versendet' ELSE status END WHERE id=?",(datetime.now(timezone.utc).isoformat(),recipient,iid))
    except sqlite3.Error:return jsonify(ok=True,warning="E-Mail angenommen; Versandstatus konnte nicht gespeichert werden. Nicht erneut senden.")
    return jsonify(ok=True)

@app.get("/api/incidents.zip")
@require_user
def api_incident_zip():
    if request.user["role"]!="admin":return jsonify(error="Nur Administratoren."),403
    try:year=valid_year(request.args.get("year"))
    except ValueError as exc:return jsonify(error=str(exc)),400
    with db_connect() as conn:rows=conn.execute("SELECT filename,pdf FROM incident_bills WHERE year=? AND pdf IS NOT NULL ORDER BY id",(year,)).fetchall()
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,"w",compression=zipfile.ZIP_DEFLATED) as z:
        for x in rows:z.writestr(x["filename"],x["pdf"])
    return Response(buf.getvalue(),mimetype="application/zip",headers={"Content-Disposition":f'attachment; filename="Einsatzrechnungen-FFNDF-{year}.zip"'})

@app.get("/api/incidents.csv")
@require_user
def api_incident_csv():
    try:year=valid_year(request.args.get("year"))
    except ValueError as exc:return jsonify(error=str(exc)),400
    with db_connect() as conn:rows=conn.execute("SELECT * FROM incident_bills WHERE year=? ORDER BY incident_date",(year,)).fetchall()
    out=io.StringIO();w=csv.writer(out,delimiter=";");w.writerow(["Einsatzdatum","Einsatznummer","Empfänger","Rechnungsnummer","Status","Betrag","Erhalten","Zahlungsdatum","Tarifversion"])
    def safe(s):
        s=str(s or "")
        return "'"+s if s[:1] in ("=","+","-","@","\t","\r") else s
    for row in rows:
        p=json.loads(row["payload"])
        w.writerow([safe(x) for x in (row["incident_date"],p["incident_number"],p["recipient"],row["invoice_number"],row["status"],row["total"],row["received"],row["payment_date"],p["tariff_title"])])
    return Response("\ufeff"+out.getvalue(),mimetype="text/csv",headers={"Content-Disposition":f'attachment; filename="Einsatzverrechnung-{year}.csv"'})

INDEX_HTML = '<!doctype html>\n<html lang="de">\n<head>\n  <meta charset="utf-8" />\n  <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover" />\n  <meta name="theme-color" content="#a71d2a" />\n  <meta name="apple-mobile-web-app-capable" content="yes" />\n  <meta name="apple-mobile-web-app-status-bar-style" content="default" />\n  <meta name="apple-mobile-web-app-title" content="FFNDF Finanzen" />\n  <title>FFNDF – Finanzmanagement</title>\n  <link rel="manifest" href="/manifest.json" />\n  <link rel="stylesheet" href="/styles.css?v=2.7.3" />\n</head>\n<body>\n<div id="toast" class="toast"></div>\n<section id="loginView" class="login-shell">\n  <div class="login-card card">\n    <div class="brand-mark">FF</div>\n    <p class="eyebrow">Feuerwehr Niederndorf</p>\n    <h1>Sponsoring & Spenden</h1>\n    <p class="muted intro">Sponsoren, Spenden, Zahlungen und Jahresabrechnungen an einem Ort.</p>\n    <div class="login-tabs"><button id="showLogin" class="primary">Anmelden</button><button id="showRegister" class="secondary">Ersteinrichtung</button></div>\n    <form id="loginForm">\n      <label>E-Mail<input id="loginEmail" type="email" autocomplete="email" required /></label>\n      <label>Passwort<input id="loginPassword" type="password" autocomplete="current-password" required /></label>\n      <button class="primary full" type="submit">Anmelden</button>\n    </form>\n    <form id="registerForm" class="hidden">\n      <label>Name<input id="regName" required /></label>\n      <label>E-Mail<input id="regEmail" type="email" required /></label>\n      <label>Passwort<input id="regPassword" type="password" minlength="12" required /></label>\n      <label>Einrichtungscode<input id="regCode" type="password" required /></label><p class="hint">Nur zur einmaligen Einrichtung des Administrators. Weitere Konten legt der Administrator an.</p>\n      <button class="primary full" type="submit">Konto anlegen</button>\n    </form>\n  </div>\n</section>\n\n<main id="readerView" class="reader-shell hidden">\n  <header class="card pad reader-head"><div><p class="eyebrow">FFNDF – FINANZMANAGEMENT</p><h1>Sponsoring-Auswertung</h1><p id="readerName" class="muted"></p></div><button id="readerLogout" type="button" class="secondary">Abmelden</button></header>\n  <div class="reader-tabs"><button id="readerYearsTab" class="primary" type="button">Jahresvergleich</button><button id="readerSponsorsTab" class="secondary" type="button">Sponsoren</button></div>\n  <section id="readerYearsPanel" class="card pad"><h2>Jahresvergleich</h2><p class="muted">Sponsoring und Geldspenden · tatsächliche Geldeingänge</p><p id="readerYearsStatus" role="status"></p><div id="readerYearsContent"></div></section>\n  <section id="readerSponsorsPanel" class="card pad hidden"><h2>Sponsoren</h2><div class="row2"><label>Jahr<select id="readerYear"></select></label><label>Suche<input id="readerSearch" type="search" placeholder="Firmenname oder Paket"></label></div><p id="readerSponsorsStatus" role="status"></p><div id="readerSponsorsContent"></div></section>\n  <details class="card pad"><summary>Eigenes Passwort ändern</summary><form id="readerPasswordForm"><label>Bisheriges Passwort<input id="readerOldPassword" type="password" autocomplete="current-password" required></label><label>Neues Passwort<input id="readerNewPassword" type="password" minlength="12" maxlength="256" autocomplete="new-password" required></label><button class="primary" type="submit">Passwort ändern</button></form></details>\n</main>\n\n<div id="appView" class="app hidden">\n  <aside class="sidebar">\n    <div class="sidebar-brand"><span class="brand-mark small">FF</span><div><b>Niederndorf</b><small>Finanzmanagement</small></div></div>\n    <nav>\n      <button data-view="dashboard" class="nav-btn active">Übersicht</button>\n      <button data-view="tasks" class="nav-btn">Aufgaben</button>\n      <button data-view="settings" class="nav-btn">Einstellungen</button>\n      <button data-view="festival" class="nav-btn">Fest &amp; Sponsoring</button>\n      <button data-view="sponsors" class="nav-btn">Sponsoren</button>\n      <button data-view="donations" class="nav-btn">Spenden</button>\n      <button data-view="incidents" class="nav-btn">Einsatzverrechnung</button>\n      <button data-view="reports" class="nav-btn">Auswertung</button>\n    </nav>\n    <div class="sidebar-bottom"><small id="userName"></small><button id="logoutBtn" class="ghost">Abmelden</button></div>\n  </aside>\n\n  <main class="main">\n    <header class="topbar">\n      <div><button id="brandHome" type="button" class="brand-home hidden" aria-label="Zur Übersicht"><img id="brandLogo" alt="Freiwillige Feuerwehr Niederndorf"></button><p id="pageSub" class="eyebrow">FFNDF – FINANZMANAGEMENT</p><h1 id="pageTitle">Finanzübersicht</h1></div>\n      <div class="top-actions"><select id="yearSelect"></select><button id="newYear" class="secondary" title="Jahr auswählen">+ Jahr</button><button id="addSponsorTop" class="primary">+ Sponsor</button><button id="addDonationTop" class="secondary">+ Spende</button></div>\n    </header>\n\n    <div class="mobile-nav">\n      <button data-view="dashboard" class="nav-btn active">Übersicht</button>\n      <button data-view="tasks" class="nav-btn">Aufgaben</button>\n      <button data-view="settings" class="nav-btn">Einstellungen</button>\n      <button data-view="festival" class="nav-btn">Fest &amp; Sponsoring</button>\n      <button data-view="sponsors" class="nav-btn">Sponsoren</button>\n      <button data-view="donations" class="nav-btn">Spenden</button>\n      <button data-view="incidents" class="nav-btn">Einsatzverrechnung</button>\n      <button data-view="reports" class="nav-btn">Auswertung</button>\n    </div>\n\n    <section id="dashboardView" class="view">\n      <div class="finance-hero card">\n        <div><span>Gesamte Geldeingänge</span><strong id="statTotal">€ 0</strong><small>Sponsoring, Geldspenden und Einsatzverrechnung · nach Bezugsjahr</small></div>\n        <div class="hero-breakdown"><div><span>Sponsoring</span><b id="heroSponsoring">€ 0</b></div><div><span>Geldspenden</span><b id="heroDonations">€ 0</b></div><div><span>Einsatzverrechnung</span><b id="heroIncidents">€ 0</b></div><div id="heroDraftCard" role="button" tabindex="0" aria-label="Einsatzentwürfe öffnen"><span>Rechnungsentwürfe</span><b id="heroDraftAmount">€ 0</b><small id="heroDraftCount">0 Entwürfe</small></div><div><span>Offene Beträge</span><b id="heroOpen">€ 0</b></div></div>\n      </div>\n      <div class="stats">\n        <article class="stat card"><span>Sponsoren</span><strong id="statSponsors">0</strong><small>im aktuellen Jahr</small></article>\n        <article class="stat card"><span>Zugesagt</span><strong id="statPledged">€ 0</strong><small>bestätigte Sponsorings</small></article>\n        <article class="stat card"><span>Sponsoring eingegangen</span><strong id="statPaid">€ 0</strong><small>bereits eingegangen</small></article>\n        <article class="stat card"><span>Sponsoring offen</span><strong id="statOpen">€ 0</strong><small>noch ausständig</small></article>\n      </div>\n      <div class="annual-actions"><button id="printAnnual" class="secondary compact">Jahresübersicht drucken</button></div><div class="stats donation-stats">\n        <article class="stat card"><span>Geldspenden erhalten</span><strong id="statDonations">€ 0</strong><small id="statDonors">0 Spenden</small></article>\n        <article class="stat card"><span>Geldspenden offen</span><strong id="statDonationOpen">€ 0</strong><small>offene Zusagen</small></article>\n        <article class="stat card"><span>Sachspenden erhalten</span><strong id="statInKind">0</strong><small id="statInKindValue">geschätzter Wert</small></article>\n        <article class="stat card"><span>Werbeleistungen offen</span><strong id="statBenefits">0</strong><small>bei zugesagten Sponsorings</small></article>\n      </div>\n      <div class="stats"><article class="stat card"><span>Einsatzrechnungen erhalten</span><strong id="incidentReceivedStat">€ 0</strong></article><article class="stat card"><span>Einsatzrechnungen offen</span><strong id="incidentOpenStat">€ 0</strong></article></div>\n      <div class="grid2">\n        <article class="card pad"><div class="section-head"><div><p class="eyebrow">Fortschritt</p><h2>Status</h2></div></div><div id="statusBars"></div></article>\n        <article class="card pad"><div class="section-head"><div><p class="eyebrow">Pakete</p><h2>Sponsoring-Pakete</h2></div></div>\n          <p id="naturalSummary" class="muted"></p><div id="dashboardPackages" class="packages"></div>\n        </article>\n      </div>\n      <article class="card pad"><div class="section-head"><div><p class="eyebrow">Zuletzt bearbeitet</p><h2>Aktuelle Sponsoren</h2></div><button id="goSponsors" class="link-btn">Alle</button></div><div id="recentSponsors" class="recent"></div></article>\n    </section>\n\n    <section id="sponsorsView" class="view hidden">\n      <div class="toolbar card sponsor-toolbar">\n        <input id="searchInput" type="search" aria-label="Sponsoren suchen" placeholder="Firma oder Ansprechpartner suchen…" />\n        <select id="statusFilter" aria-label="Status filtern"><option value="">Alle Status</option></select><select id="planSponsorFilter" aria-label="Sonderfilter"><option value="">Alle Sponsoren</option><option value="priority">Früh abrechnen</option><option value="excluded">Zahlungsschluss verpasst</option><option value="logo">Logo ungeklärt</option></select>\n        <details id="sponsorTools" class="sponsor-tools">\n          <summary aria-label="Weitere Sponsorenaktionen" title="Weitere Aktionen"><span aria-hidden="true">⋯</span></summary>\n          <div class="sponsor-tools-panel">\n            <button type="button" id="exportBtn">CSV exportieren</button>\n            <button type="button" id="rolloverBtn">Jahr übernehmen</button>\n          </div>\n        </details>\n      </div>\n      <div id="sponsorsBody" class="card sponsor-list" aria-label="Sponsorenliste"></div>\n    </section>\n\n    <section id="donationsView" class="view hidden">\n  <div class="toolbar card">\n    <input id="donSearch" placeholder="Spender, Zweck oder Beschreibung suchen…" />\n    <select id="donFilter"><option value="">Alle Spenden</option><option value="Geldspende">Geldspenden</option><option value="Sachspende">Sachspenden</option><option value="open">Offene Zusagen</option><option value="thanks">Dank offen</option><option value="cancelled">Storniert</option></select>\n    <button id="donExport" class="secondary">CSV</button><button id="addDonation" class="primary">+ Spende</button>\n  </div>\n  <div class="card table-wrap"><table class="donation-table"><thead><tr><th>Spender / Zweck</th><th>Art</th><th>Zusage / Wert</th><th>Eingang</th><th>Dank</th><th></th></tr></thead><tbody id="donationBody"></tbody></table></div>\n</section>\n<section id="tasksView" class="view hidden"><article class="card pad"><h2>Sponsoring-Zeitplan &amp; fällige Aufgaben</h2><div id="planTasks"></div><button type="button" class="secondary" id="planGo">Zur Sponsoringplanung</button></article><article class="card pad"><h2>Offene Einsatzrechnungen</h2><div id="incidentTasks"></div></article>\n  <article class="card pad work-card">\n    <div class="section-head"><div><h2>Druckdaten &amp; Werbeleistungen</h2><p class="muted hint">Leistung auswählen und die enthaltenen Sponsoren direkt abhaken.</p></div></div>\n    <div class="work-controls">\n      <label>Werbeleistung<select id="workBenefit"><option value="">Leistung auswählen …</option></select></label>\n      <label class="work-check"><input id="workOnlyConfirmed" type="checkbox" /> Nur zugesagte Sponsoren</label>\n      <label class="work-check"><input id="workOnlyOpen" type="checkbox" /> Nur offene Leistungen</label>\n    </div>\n    <div id="workProgress" class="work-progress hidden"><div><b id="workCount"></b><span id="workMissingLogos"></span></div><div class="work-track"><i id="workBar"></i></div></div>\n    <div id="workRows" class="work-rows" aria-live="polite"></div>\n  </article>\n  <div class="grid2"><article class="card pad"><div class="section-head"><h2>Offene Sponsoringzahlungen</h2></div><div id="paymentTasks" class="recent"></div></article><article class="card pad"><div class="section-head"><h2>Offene Werbeleistungen</h2></div><div id="benefitTasks" class="recent"></div></article></div>\n  <article class="card pad"><h2>Zahlungsbestätigung senden</h2><div id="receiptTasks" class="recent"></div></article><div class="grid2"><article class="card pad"><div class="section-head"><h2>Offene Spendenzusagen</h2></div><div id="donationTasks" class="recent"></div></article><article class="card pad"><div class="section-head"><h2>Dank noch offen</h2></div><div id="thanksTasks" class="recent"></div></article></div>\n</section>\n\n    <section id="festivalView" class="view hidden">\n      <article class="card pad plan-card"><h2>Sponsoring-Zeitplan</h2><p class="muted hint" id="planNext"></p><div id="planTimeline"></div><details id="planEdit"><summary>Termine bearbeiten / ins nächste Jahr übernehmen</summary><form id="planForm">\n <div class="form-grid"><label>Sponsoringstart<input type="date" id="planStart"></label><label>Anfragen versenden<input type="date" id="planRequest"></label><label>Letzter Zahlungseingang<input type="date" id="planCutoff"></label><label>Sponsoringabschluss<input type="date" id="planClose"></label><label>1. Erinnerung (Tage vorher)<input id="planReminder1" type="number" min="1" max="120" required></label><label>2. Erinnerung (Tage vorher)<input id="planReminder2" type="number" min="1" max="120" required></label></div>\n <div class="checklist" id="planFixedDone"></div><p class="muted hint">Festbeginn und Rückmeldefrist werden aus den Festdaten weiter unten übernommen. Der Zahlungsschluss schließt unbezahlte oder verspätet bezahlte Sponsoren aus offenen Werbeleistungen aus.</p>\n <h3>Termine der Werbeleistungen &amp; weitere Termine</h3><div id="planEvents"></div><button type="button" class="secondary" id="planAddEvent">+ Termin</button>\n <div class="dialog-actions"><button type="submit" class="primary">Zeitplan speichern</button></div><div class="form-grid"><label>Vorlagenjahr<select id="planCopyYear"></select></label><button type="button" class="secondary" id="planCopy">Zeitplan übernehmen</button></div><p id="planMessage" role="status"></p></form></details>\n </article>\n <article class="card pad"><h2>Sponsoring-Abwicklung</h2><div id="planQueues"></div><div id="planExcluded"></div><button class="secondary" type="button" id="planDuDefault">Bestehende Kontakte auf Du umstellen</button></article>\n <form id="festivalForm" class="festival-form">\n        <article class="card pad festival-intro">\n          <div class="section-head"><div><h2 id="festivalYear">Festdaten</h2><p class="muted hint" id="festivalSaved">Einstellungen gelten nur für das ausgewählte Jahr.</p></div></div>\n          <div class="form-grid">\n            <label class="span2">Veranstaltungsname<input id="festName" required maxlength="160" placeholder="Feuerwehrfest" /></label>\n            <label>Festbeginn (Datum)<input id="festStart" type="date" /></label>\n            <label>Festende (Datum)<input id="festEnd" type="date" /></label>\n            <label>Beginn (Uhrzeit)<input id="festStartTime" type="time" /></label>\n            <label>Ende (Uhrzeit)<input id="festEndTime" type="time" /></label>\n            <label class="span2">Veranstaltungsort<input id="festVenue" maxlength="500" /></label>\n            <label class="span2">Organisation / Ansprechpartner<input id="festContact" maxlength="500" placeholder="Name, Telefon oder E-Mail" /></label>\n            <label class="span2">Festdetails / Programm<textarea id="festNotes" rows="4" maxlength="8000"></textarea></label>\n          </div>\n        </article>\n        <article class="card pad">\n          <h2>Sponsoring</h2>\n          <div class="form-grid">\n            <label>Frist für Sponsoring-Zusagen<input type="date" id="festDeadline" /></label>\n            <label>Monitorwerbung ab (Datum)<input type="date" id="festMonitorStart"></label><label>Standard-Zahlungsfrist (Datum)<input type="date" id="festPayment" /></label>\n            <label class="span2">Informationen und Vereinbarungen<textarea id="festSponsorNotes" rows="3" maxlength="8000"></textarea></label>\n          </div>\n          <div class="festival-copy">\n            <label>Pakete und Werbeleistungen aus einem anderen Jahr übernehmen<select id="festCopyYear" aria-label="Vorlagenjahr"></select></label>\n            <button type="button" class="secondary" id="festCopy">Vorlage laden</button>\n          </div>\n          <p class="muted hint">Nur Vorlage für Preise und Leistungen, keine Sponsorendaten oder Festtermine.</p>\n        </article>\n        <article class="card pad">\n          <h2>Werbeleistungen</h2>\n          <p class="muted hint">Alle Leistungen, die in diesem Jahr angeboten werden. Änderungen wirken sich nur auf neue Vereinbarungen aus.</p>\n          <div id="festCatalog" class="festival-catalog"></div>\n          <div class="festival-add"><input id="festNewBenefit" maxlength="180" aria-label="Neue Werbeleistung" placeholder="z. B. Logo auf Festplakat" /><button type="button" id="festAddBenefit" class="secondary">+ Hinzufügen</button></div>\n        </article>\n        <article class="card pad">\n          <h2>Sponsoring-Pakete</h2>\n          <p class="muted hint">Preis und gewünschte Standardleistungen für jedes Paket festlegen.</p>\n          <div id="festPackages" class="festival-packages"></div><section class="festival-package"><label class="checkbox-line"><input id="festMainEnabled" type="checkbox"> Hauptsponsor anbieten</label><label>Aufpreis Zusatz Hauptsponsor (€)<input id="festMainSurcharge" type="number" step="0.01" min="0"></label><p class="muted hint">Festplakat und Titelseite des Festflyers · ein Hauptsponsor pro Jahr.</p></section>\n        </article>\n        <div class="festival-save card pad">\n          <p class="muted hint">Bestehende Sponsorvereinbarungen bleiben beim Speichern unverändert.</p>\n          <button type="submit" class="primary" id="saveFestival">Jahreseinstellungen speichern</button>\n        </div>\n      </form>\n      <article class="card pad"><h2>Sponsoringübersicht</h2><p id="overviewStatus" class="muted"></p><div class="document-actions"><button type="button" id="overviewGenerate" class="secondary">PDF-Vorschau erzeugen</button><button type="button" id="overviewUpload" class="secondary">Fertiges PDF hochladen</button><input type="file" id="overviewFile" accept="application/pdf" hidden><button type="button" id="overviewRelease" class="primary">Fertig zur Veröffentlichung</button><button type="button" id="overviewRevise" class="secondary hidden">Neue Revision beginnen</button></div><div id="overviewVersions"></div><div id="historicalOffer"></div></article>\n    </section>\n\n    <section id="incidentsView" class="view hidden">\n  <article class="card pad"><div class="section-head"><div><h2>Einsatzverrechnung</h2><p class="muted hint">Einsätze, Kostenersatz und Zahlungen für das ausgewählte Jahr.</p></div><button id="newIncident" class="primary">+ Einsatz</button></div><div class="form-grid"><label>Suche<input id="incidentSearch" placeholder="Einsatznummer, Ort, Empfänger"></label><label>Status<select id="incidentFilter"><option value="">Alle Status</option><option>Entwurf</option><option>Rechnung erstellt</option><option>Rechnung versendet</option><option>Teilzahlung</option><option>Bezahlt</option><option>Kostenfrei</option></select></label></div></article>\n  <div id="incidentList" class="card sponsor-list"></div>\n</section>\n<section id="reportsView" class="view hidden">\n  <article class="card pad comparison-card"><div class="section-head comparison-heading"><div><h2>Jahresvergleich</h2><p class="muted hint">Geldeingänge nach Bezugsjahr</p></div><label>Zeitraum<select id="compareRange"><option value="all" selected>Alle Jahre</option><option value="10">Letzte 10 Jahre</option><option value="5">Letzte 5 Jahre</option><option value="3">Letzte 3 Jahre</option></select></label><label>Bereich<select id="compareScope"><option value="all">Alle Geldeingänge</option><option value="sponsoring">Sponsoring &amp; Spenden</option></select></label></div>\n  <div id="comparisonStatus" role="status" class="muted">Jahresdaten werden geladen ...</div><div id="comparisonContent"></div></article>\n  <article class="card pad"><h2>Jahresauswertung</h2><div id="financeReport"></div><div class="document-actions"><button class="secondary" id="reportAnnual">Sponsoring &amp; Spenden drucken</button><button class="secondary" id="reportIncidentCsv">Einsatzverrechnung CSV</button><button class="secondary" id="reportPrint">Finanzübersicht drucken</button></div></article>\n</section>\n<section id="settingsView" class="view hidden"><article id="membersCard" class="card pad hidden"><div class="section-head"><div><h2>Mitglieder</h2><p class="muted hint">Kommandant und Kassier: nur Sponsoring-Auswertung und Sponsorenliste lesen. Weitere Mitglieder: normale Arbeitsrechte.</p></div><button type="button" class="secondary" id="memberAdd">+ Mitglied</button></div><p id="membersStatus" class="muted" role="status"></p><div id="memberList"></div>\n  <form id="memberForm" class="form-grid hidden"><h3 class="span2" id="memberFormTitle">Mitglied hinzufügen</h3><input type="hidden" id="memberId"><label class="span2">Name<input id="memberName" required maxlength="120" autocomplete="off"></label><label class="span2">E-Mail<input id="memberEmail" required type="email" maxlength="254" autocomplete="off"></label><label class="span2">Funktion<select id="memberRole"><option value="commander">Kommandant</option><option value="treasurer">Kassier</option><option value="user">Mitglied</option></select></label><label class="span2"><span id="memberPasswordLabel">Startpasswort</span><input id="memberPassword" type="password" minlength="12" maxlength="256" autocomplete="new-password"></label><p class="span2 hint muted">Mindestens 12 Zeichen. Zugangsdaten persönlich und sicher weitergeben. Mitglieder können ihr Passwort selbst ändern.</p><label class="span2 checkbox-line hidden" id="memberActiveWrap"><input id="memberActive" type="checkbox" checked>Konto aktiv</label><div class="span2 member-actions"><button class="secondary" type="button" id="memberCancel">Abbrechen</button><button type="submit" class="primary" id="memberSave">Speichern</button></div></form></article><details class="card pad invoice-layout-card" id="tariffCard"><summary><b>Einsatzverrechnung – Tarifordnung</b><span>Gültigkeit und Tarife verwalten</span></summary>\n<p class="muted hint">Die hinterlegte ÖBFV-Tarifordnung muss für die örtliche Abrechnung geprüft werden. Neue Tarifversionen ändern keine bereits freigegebenen Rechnungen.</p>\n<label>Tarif zum Datum<input type="date" id="tariffDate"></label><div id="tariffInfo"></div><button type="button" class="secondary" id="tariffApprove">Örtliche Gültigkeit bestätigen</button>\n<details><summary>Neue Tarifversion vorbereiten</summary><form id="tariffForm"><label>Gültig ab<input id="tariffEffective" type="date" required></label><label>Bezeichnung<input id="tariffTitle" required maxlength="200"></label><label>Quelle / Beschluss<input id="tariffSource" required maxlength="500"></label><div id="tariffRates"></div><button class="primary" type="submit">Neue Tarifversion speichern</button></form></details>\n<p id="tariffError" role="alert"></p></details>\n<article class="card pad" id="incidentArchiveCard"><h2>Einsatzrechnungen archivieren</h2><p class="muted hint">Alle freigegebenen PDFs des ausgewählten Jahres.</p><button id="zipIncidents" class="secondary">Einsatzrechnungen als ZIP herunterladen</button></article>\n\n      <article class="card pad hidden" id="archiveCard"><h2>Rechnungsarchiv</h2><p class="muted">Rechnungen des ausgewählten Jahres als ZIP für das Feuerwehr-NAS sichern. Ältere, nicht archivierte Rechnungen werden gesondert als nachträglich erzeugt gekennzeichnet.</p><button id="zipInvoices" type="button" class="secondary">Rechnungen als ZIP herunterladen</button></article><article class="card pad update-card" id="updateCard">\n          <div class="section-head"><div><h2>System &amp; Updates</h2><p class="muted" id="updateStatus">Versionsstand wird geladen …</p></div><button id="checkUpdate" class="secondary compact">Updates suchen</button></div>\n          <div class="update-versions"><div><small>Installiert</small><strong id="installedVersion">—</strong></div><div><small>Verfügbar auf GitHub</small><strong id="remoteVersion">—</strong></div></div>\n          <div id="updateAdmin" class="hidden"><button id="installUpdate" type="button" class="primary hidden">Update installieren</button><p id="updateJob" role="status" class="muted"></p><details id="manualUpdate"><summary>Einmalige Einrichtung / manuelle Installation über Termius</summary><p class="hint">Nur FFNDf wird aktualisiert. Die Datenbank wird vorher gesichert.</p><div class="update-copy"><textarea id="installCommand" readonly rows="3" aria-label="Installationsbefehl"></textarea><button id="copyUpdate" class="primary">Befehl kopieren</button></div></details></div>\n          <h3>Versionshistorie</h3><div id="updateHistory"></div>\n        </article>\n      <details id="mailSettingsCard" class="card pad invoice-layout-card hidden">\n  <summary><b>E-Mail-Versand</b><span>SMTP und Signatur</span></summary>\n  <form id="mailSettingsForm" class="form-grid">\n    <p class="span2 muted hint">Einmalig die SMTP-Daten des Feuerwehr-Postfachs hinterlegen. Das Passwort bleibt lokal auf dem Raspberry Pi.</p>\n    <label class="span2">SMTP-Server<input id="smtpHost" placeholder="smtp.example.at" maxlength="253"></label>\n    <label>Port<input id="smtpPort" type="number" value="587" min="1" max="65535"></label>\n    <label>Verschlüsselung<select id="smtpSecurity"><option value="starttls">STARTTLS</option><option value="ssl">SSL/TLS</option></select></label>\n    <label class="span2">Benutzername<input id="smtpUsername" autocomplete="off"></label>\n    <label class="span2">SMTP-Passwort / App-Passwort<input id="smtpPassword" type="password" autocomplete="new-password" placeholder="Leer lassen, um gespeichertes Passwort zu behalten"></label>\n    <label class="span2 checkbox-line"><input type="checkbox" id="smtpClear">Gespeichertes Passwort entfernen</label>\n    <label class="span2">Absender-E-Mail<input id="smtpSender" type="email"></label>\n    <label class="span2">Absendername<input id="smtpSenderName"></label>\n    <label class="span2">E-Mail-Signatur<textarea id="smtpSignature" rows="5" placeholder="Leer = Bearbeiter und Feuerwehr-Kontaktdaten"></textarea></label>\n    <p id="smtpStatus" class="span2 muted" role="status"></p>\n    <button type="submit" class="primary span2" id="smtpSave">E-Mail-Einstellungen speichern</button>\n  </form>\n</details>\n<details id="invoiceLayoutCard" class="card pad invoice-layout-card hidden">\n        <summary><b>Rechnungsvorlage</b><span>Briefkopf, Kommandant &amp; Bankdaten</span></summary>\n        <form id="invoiceLayoutForm">\n          <div class="layout-import">\n            <label>Rechnungsvorlage importieren<input id="invoiceImport" type="file" accept=".json,.pdf,application/json,application/pdf" /></label>\n            <p class="muted hint">Die vorbereitete A4-PDF oder JSON-Datei befüllt die Einstellungen. Angaben prüfen und anschließend speichern.</p>\n          </div>\n          <div id="invoicePdfInfo" class="hidden">\n            <p class="muted hint"><b>PDF-Briefvorlage aktiv.</b> Logo, Kommandantenbereich, Unterschrift und Fußzeile stammen fest aus der PDF. Bei langen Rechnungen wird das flexible Layout mit denselben Bildern verwendet.</p>\n            <button type="button" class="secondary compact" id="invPdfRemove">PDF-Vorlage entfernen</button>\n          </div>\n          <div class="form-grid">\n            <label class="span2">Name der Feuerwehr<input id="invOrg" required maxlength="1000" /></label>\n            <label class="span2">Adresse der Feuerwehr<textarea id="invAddress" rows="2" maxlength="1000"></textarea></label>\n            <label>Telefon Feuerwehr<input id="invPhone" maxlength="1000" /></label><label>E-Mail Feuerwehr<input id="invEmail" type="email" maxlength="1000" /></label>\n            <label>Ort der Rechnung<input id="invPlace" maxlength="500" /></label><label>Website<input id="invWebsite" maxlength="500" /></label>\n            <label>Funktion im Briefkopf<input id="invTitle" maxlength="500" /></label><label>Kommandant / Name<input id="invCommander" maxlength="500" /></label>\n            <label>Telefon Kommandant<input id="invCommanderPhone" maxlength="500" /></label><label>E-Mail Kommandant<input id="invCommanderEmail" type="email" maxlength="500" /></label>\n            <label class="span2">Bearbeiter<input id="invEditor" maxlength="500" /></label>\n            <label class="span2">Kontoinhaber (optional)<input id="invHolder" maxlength="500" /></label>\n            <label>IBAN Sparkasse<input id="invIban" maxlength="1000" /></label><label>BIC Sparkasse<input id="invBic" maxlength="1000" /></label>\n            <label class="span2">Verwendungszweck<input id="invReference" maxlength="500" /><small class="muted">Jahreszahl: {year} · Rechnungsnummer: {invoice}</small></label>\n          </div>\n          <div class="invoice-artwork">\n            <div class="invoice-art-item"><b>Logo im Briefkopf</b><img id="invLogoPreview" class="invoice-art-preview hidden" alt="Logo-Vorschau" /><label>Logo auswählen (JPG/PNG)<input id="invLogoFile" type="file" accept=".jpg,.jpeg,.png" /></label><button type="button" class="secondary compact" id="invLogoRemove">Logo entfernen</button></div>\n            <div class="invoice-art-item"><b>Unterschrift des Kommandanten</b><img id="invSignaturePreview" class="invoice-art-preview hidden" alt="Unterschriftsvorschau" /><label>Freigegebene Unterschriftsgrafik (JPG/PNG)<input id="invSignatureFile" type="file" accept=".jpg,.jpeg,.png" /></label><button type="button" class="secondary compact" id="invSignatureRemove">Unterschrift entfernen</button><label class="work-check"><input id="invUseSignature" type="checkbox" /> Auf Rechnungen automatisch einfügen</label></div>\n          </div>\n          <p class="muted hint">Bilder je max. 300 KB. Logo und Unterschrift werden nur auf deinem Raspberry Pi gespeichert. Absender- und Bankdaten werden auch in die Organisationseinstellungen übernommen.</p>\n          <button type="submit" class="primary" id="invSave">Rechnungsvorlage speichern</button>\n        </form>\n      </details>\n      <div class="settings-grid">\n        <form id="settingsForm" class="card pad">\n          <p class="eyebrow">Organisation & Rechnungen</p><h2>Feuerwehr Niederndorf</h2>\n          <div class="row2"><label>Organisation<input id="setOrganization" /></label><label>Standard-Festname<input id="setEventName" /></label></div>\n          <label>Adresse<textarea id="setAddress"></textarea></label>\n          <div class="row2"><label>E-Mail<input id="setEmail" type="email" /></label><label>Telefon<input id="setPhone" /></label></div>\n          <h3>Sparkasse · Unterstützungen</h3><p class="muted hint">Sponsoring und Spenden</p><div class="row2"><label>IBAN<input id="setIban" /></label><label>BIC<input id="setBic" /></label></div>\n          <label>Bank<input id="setBank" /></label>\n          <hr/><h3>Raiffeisen · übriger Zahlungsverkehr</h3><p class="muted hint">Einsatzverrechnungen und sonstige Einnahmen/Ausgaben. Ohne gültiges separates Konto können Einsatzrechnungen nicht freigegeben werden.</p>\n          <div class="row2"><label>IBAN<input id="setRaikaIban" maxlength="42" autocomplete="off" /></label><label>BIC<input id="setRaikaBic" maxlength="11" autocomplete="off" /></label></div>\n          <label>Bank<input id="setRaikaBank" placeholder="Raiffeisenbank" maxlength="200" /></label>\n          <label>Kontoinhaber (optional)<input id="setRaikaHolder" maxlength="70" /></label>\n          <hr/><label>Rechnungs-Präfix<input id="setPrefix" /></label>\n          <label>Zahlungsziel (Tage)<input id="setDueDays" type="number" min="0" /></label>\n          <label>Rechnungshinweis (Umsatzsteuer)<textarea id="setTaxNote"></textarea></label>\n          <label class="work-check"><input id="setShowInvoiceNumber" type="checkbox" /> Rechnungsnummer auf der Rechnung anzeigen</label>\n          <p class="muted hint">Interne Nummern bleiben gespeichert. Die Anzeige nur ausblenden, wenn dies für eure Rechnungen zulässig ist.</p>\n          <button class="primary" type="submit">Einstellungen speichern</button>\n        </form>\n        <form id="passwordForm" class="card pad compact-form">\n          <p class="eyebrow">Sicherheit</p><h2>Passwort ändern</h2>\n          <label>Aktuelles Passwort<input id="pwCurrent" type="password" /></label>\n          <label>Neues Passwort<input id="pwNew" type="password" minlength="12" /></label>\n          <button class="secondary" type="submit">Passwort ändern</button>\n        </form>\n      </div>\n      <button id="mobileLogout" class="secondary mobile-logout-settings" type="button">Abmelden</button>\n    </section>\n  </main>\n</div>\n\n<dialog id="sponsorDialog">\n  <form id="sponsorForm" class="dialog-card">\n    <div class="dialog-head"><div><h2 id="dialogTitle">Sponsor hinzufügen</h2><p class="muted">Kontaktdaten, Paket und Zahlungsstatus</p></div><button type="button" id="closeDialog" class="icon-btn">×</button></div>\n    <input type="hidden" id="spId" />\n    <div class="form-grid">\n      <label class="span2">Firma *<input id="spCompany" required /></label>\n      <label>Ansprechpartner<input id="spContact" /></label><label>Telefon<input id="spPhone" /></label>\n      <label>E-Mail<input id="spEmail" type="email" /></label><label>Adresszusatz (optional)<input id="spAddressAddition" maxlength="250" placeholder="z. B. Abteilung, c/o" /></label><label class="span2">Adresse<input id="spAddress" /></label>\n      <label>Vorname für E-Mails (optional)<input id="spFirstName" maxlength="100" placeholder="z. B. Martin"></label><label>Ansprache<select id="spSalutationMode"><option value="du">Per Du</option><option value="sie">Per Sie</option></select></label><label class="span2">Persönliche Rechnungsanrede (optional)<input id="spInvoiceSalutation" maxlength="250" placeholder="z. B. Liebe Maria," /></label>\n      <div class="span2 sponsor-panel"><label class="work-check"><input id="spEarlyInvoice" type="checkbox"> Bevorzugt frühzeitig abrechnen</label><label>Interne Bemerkung zum Zahlungsverhalten<textarea id="spPaymentNote" maxlength="1000" rows="2"></textarea></label><label class="work-check"><input id="spPaymentException" type="checkbox"> Ausnahme vom Zahlungsschluss genehmigt</label></div><div class="span2 logo-editor">\n        <b>Sponsorlogo</b>\n        <label class="work-check"><input id="spLogoReceived" type="checkbox" /> Logo vorhanden</label><label class="work-check"><input id="spLogoConfirmed" type="checkbox"> Logo für dieses Festjahr bestätigt / kein Logo erforderlich</label>\n        <div id="spLogoStored" class="logo-stored hidden"><a id="spLogoDownload" class="logo-download" download></a><button type="button" class="secondary compact" id="spLogoRemove">Entfernen</button></div>\n        <label class="logo-file-label">Logodatei hochladen<input id="spLogoFile" type="file" accept=".png,.jpg,.jpeg,.webp,.pdf,.svg,.eps,.ai" /></label>\n        <div id="spLogoPending" class="logo-stored hidden"><span id="spLogoPendingName" class="muted"></span><button type="button" class="secondary compact" id="spLogoClear">Auswahl löschen</button></div>\n        <p id="spLogoInfo" class="muted hint">PNG, JPG, WebP, PDF, SVG, EPS oder AI · maximal 10 MB. Speichern übernimmt die Datei.</p>\n      </div>\n      <label>Paket<select id="spPackage"><option value="">Noch kein Paket gewählt</option><option>Bronze</option><option>Silber</option><option>Gold</option></select></label><label>Betrag (€)<input id="spAmount" type="number" step="0.01" min="0" /></label>\n      <div class="span2 checklist"><label class="check-item"><input id="spNatural" type="checkbox"> Naturalvergütung (Gold)</label><div id="spNaturalDetails" class="hidden"><label>Zur Verfügung gestellte Waren / Leistungen<textarea id="spNaturalDescription" rows="2" maxlength="2000"></textarea></label><label>Davon durch Naturalvergütung gedeckt (€)<input id="spNaturalValue" type="number" step="0.01" min="0"></label></div><label class="check-item"><input id="spMain" type="checkbox"> Hauptsponsor <small id="spMainHint"></small></label></div><label>Status<select id="spStatus"></select><small class="muted hint">Wird bei Zusage, Rechnung, Zahlung und erledigten Leistungen automatisch aktualisiert.</small></label><div class="span2 hidden" id="confirmPackageRow"><button type="button" class="secondary compact" id="confirmPackage">Dieses Paket als zugesagt bestätigen</button></div><label class="span2 checkbox-line"><input id="spFollowUp" type="checkbox"> Nachfassen erforderlich</label><label class="checkbox-line"><input id="spPaid" type="checkbox" /> <span id="paidLabel">Offen</span></label>\n      <label>Zahlungsart<select id="spPaymentMethod"><option value="">Nicht festgelegt</option><option value="ueberweisung">Überweisung</option><option value="bar">Bar bezahlt</option></select></label><label>Bereits erhalten (€)<input id="spReceived" type="number" step="0.01" min="0" required /></label><label>Datum letzter Zahlungseingang<input id="spPaymentDate" type="date" /><small class="muted hint payment-date-hint">Datum der zuletzt erhaltenen Zahlung. Bei Teilzahlungen bitte aktualisieren; ohne Datum wird bei Geldeingang heute eingetragen.</small></label><label>Fällig am<input id="spDueDate" type="date" /></label>\n      <div class="span2"><div class="section-head sponsor-choice-heading"><div><b>Vereinbarte Gegenleistungen</b><p class="muted hint">Paketleistungen sind vorausgewählt und können angepasst werden.</p></div></div>\n        <input type="hidden" id="spBenefits" />\n        <div id="spBenefitChoices" class="checklist sponsor-choice-list"></div>\n        <button type="button" id="spAddBenefit" class="secondary">+ Zusätzliche Leistung</button>\n      </div>\n      <div class="span2"><b>Erledigte Werbeleistungen</b><p class="muted hint">Hier nur bereits umgesetzte Leistungen abhaken.</p><div id="benefitChecks" class="checklist"></div></div><label class="span2">Notizen<textarea id="spNotes" rows="4"></textarea></label>\n    </div>\n    <p id="spSaveError" role="alert" class="hidden form-error"></p><div id="documentActions" class="document-actions hidden"><button type="button" id="spRequestMail" class="secondary">Sponsoringanfrage senden</button><button type="button" id="spReceiptMail" class="secondary">Zahlungsbestätigung senden</button><button type="button" id="spReceiptDone" class="secondary hidden">Bestätigung nicht erforderlich / erledigt</button><button type="button" id="printInvoice" class="secondary">Rechnung</button><button type="button" id="printReceipt" class="secondary">Zahlungsbestätigung</button></div>\n    <div class="dialog-actions"><button type="button" id="deleteSponsor" class="danger hidden">Löschen</button><span class="spacer"></span><button type="button" id="closeDialog2" class="secondary">Abbrechen</button><button type="submit" class="primary">Speichern</button></div>\n  </form>\n</dialog>\n\n<dialog id="extraBenefitDialog" aria-labelledby="extraBenefitTitle">\n  <form id="extraBenefitForm" class="dialog-card">\n    <div class="dialog-head"><h2 id="extraBenefitTitle">Zusätzliche Leistung</h2><button type="button" id="closeExtraBenefit" class="icon-btn" aria-label="Schließen">×</button></div>\n    <label>Leistung<input id="spExtraBenefit" maxlength="180" required autofocus placeholder="z. B. Banner beim Fest" /></label>\n    <div class="dialog-actions"><button type="button" id="cancelExtraBenefit" class="secondary">Abbrechen</button><button type="submit" class="primary">Speichern</button></div>\n  </form>\n</dialog>\n\n<dialog id="planMailDialog"><div class="dialog-card"><div class="dialog-head"><h2 id="planMailTitle">E-Mails vorbereiten</h2><button type="button" class="icon-btn" id="planMailClose">×</button></div><p class="muted" id="planMailStatus"></p><div id="planMailRows"></div><div class="dialog-actions"><button type="button" id="planMailSend" class="primary" disabled>Ausgewählte versenden</button></div></div></dialog>\n<dialog id="invoicePreviewDialog" aria-labelledby="invoicePreviewTitle">\n  <div class="invoice-preview-toolbar">\n    <div class="invoice-preview-heading"><h2 id="invoicePreviewTitle">Rechnung</h2><p id="invoicePreviewCompany" class="muted"></p></div>\n    <a id="invoicePdfDownload" class="secondary hidden" download>PDF speichern</a>\n    <button type="button" id="invoiceMailOpen" class="secondary hidden">E-Mail</button>\n    <button type="button" id="invoicePrintPreview" class="secondary hidden">Drucken</button>\n    <button type="button" id="closeInvoicePreview" class="icon-btn invoice-close" aria-label="Rechnung schließen" title="Rechnung schließen">×</button>\n  </div>\n  <div id="invoiceZoomToolbar" class="invoice-zoom-toolbar hidden" aria-label="Ansicht vergrößern oder verkleinern">\n    <div class="invoice-zoom-group">\n      <button type="button" class="secondary" id="invoiceZoomOut" aria-label="Verkleinern">−</button>\n      <button type="button" class="secondary" id="invoiceZoomFit">Ganze Seite</button>\n      <button type="button" class="secondary" id="invoiceZoomIn" aria-label="Vergrößern">+</button>\n    </div>\n    <div id="invoicePageControls" class="invoice-page-controls hidden">\n      <button type="button" class="secondary" id="invoicePrevPage" aria-label="Vorherige Seite">‹</button>\n      <span id="invoicePageLabel" aria-live="polite"></span>\n      <button type="button" class="secondary" id="invoiceNextPage" aria-label="Nächste Seite">›</button>\n    </div>\n  </div>\n  <div id="invoicePreviewLoading" role="status">Rechnung wird geladen …</div>\n  <div id="invoicePreviewScroll" class="hidden"><div id="invoicePreviewCanvas"><img id="invoicePreviewImage" alt="Vollständige Rechnungsvorschau" draggable="false" /></div></div>\n  <iframe id="invoicePreviewFrame" class="hidden" title="Rechnungsvorschau" src="about:blank"></iframe>\n</dialog>\n\n<dialog id="incidentDialog"><form id="incidentForm" class="dialog-card">\n  <div class="dialog-head"><div><h2 id="incidentTitle">Einsatz erfassen</h2><p class="muted hint">Tarif zum Einsatzdatum</p></div><button type="button" class="icon-btn" id="incidentClose" aria-label="Schließen">×</button></div>\n  <div class="dialog-body"><input type="hidden" id="incidentId">\n  <div class="form-grid">\n    <label>Einsatzdatum<input type="date" id="incDate" required></label><label>Einsatznummer<input id="incNumber" required maxlength="100"></label>\n    <label class="span2">Einsatzort<input id="incLocation" maxlength="500"></label><label class="span2">Einsatzbeschreibung<textarea id="incDescription" required maxlength="3000" rows="3"></textarea></label>\n    <label class="span2">Rechnungsempfänger<input id="incRecipient" maxlength="250"></label><label class="span2">Ansprechpartner<input id="incContact" maxlength="250"></label>\n    <label class="span2">Adresse<textarea id="incAddress" maxlength="500" rows="3"></textarea></label><label class="span2">E-Mail<input id="incEmail" type="email" maxlength="254"></label>\n    <label>Versicherung<input id="incInsurance" maxlength="250"></label><label>Schadennummer / Referenz<input id="incReference" maxlength="150"></label>\n    <label class="span2">Kostenpflicht<select id="incChargeable"><option value="unreviewed">Noch zu prüfen</option><option value="yes">Kostenpflichtig</option><option value="no">Kostenfrei</option></select></label>\n    <label class="span2">Rechtsgrundlage / Begründung<textarea id="incLegal" rows="3" maxlength="1000" placeholder="Örtliche Tarifgrundlage und Grund für die Kostenpflicht oder Kostenfreiheit"></textarea></label>\n  </div>\n  <section class="sponsor-panel"><h3>Tarifpositionen</h3><p id="incTariffInfo" class="muted"></p><label>Tarif suchen<input id="incTariffSearch" type="search" placeholder="z. B. TLF, Personal, 2.04"></label><label>Tarifposition<select id="incTariffSelect"></select></label><button type="button" class="secondary" id="incAddLine">+ Position hinzufügen</button><div id="incLines"></div></section>\n  <label class="checkbox-line"><input id="incReviewed" type="checkbox"> Kostenpflicht, Tarifgrundlage, Mengen und enthaltene Fahrzeugausrüstung geprüft</label>\n  <div id="incCalculation" class="muted"></div><button type="button" class="secondary" id="incCalc">Betrag berechnen</button><p class="muted" id="incError" role="alert"></p>\n  </div><div class="dialog-actions"><button type="button" class="secondary" id="incCancel">Abbrechen</button><button class="primary" type="submit" id="incSave">Entwurf speichern</button></div>\n</form></dialog>\n<dialog id="incidentPaymentDialog"><form id="incidentPaymentForm" class="dialog-card"><div class="dialog-head"><h2>Zahlung erfassen</h2><button class="icon-btn" type="button" id="incPaymentClose" aria-label="Schließen">×</button></div><div class="dialog-body"><input type="hidden" id="incPaymentId"><p id="incPaymentTotal"></p><label>Insgesamt erhalten (€)<input type="number" step=".01" min="0" required id="incReceived"></label><label>Zahlungsdatum<input id="incPaymentDate" type="date"></label><button type="button" class="secondary" id="incPayFull">Vollständig bezahlt</button><p id="incPaymentError" role="alert"></p></div><div class="dialog-actions"><button type="submit" class="primary">Speichern</button></div></form></dialog>\n<dialog id="invoiceMailDialog"><form id="invoiceMailForm" class="dialog-card">\n  <div class="dialog-head"><div><h2 id="documentMailTitle">Rechnung per E-Mail</h2><p class="muted" id="mailFrom"></p></div><button type="button" class="icon-btn" id="mailClose" aria-label="Schließen">×</button></div>\n  <div class="form-grid">\n    <label class="span2">An<input id="mailTo" type="email" required maxlength="254"></label>\n    <label class="span2">Betreff<input id="mailSubject" required maxlength="300"></label>\n    <label class="span2">Nachricht<textarea id="mailBody" rows="9" required maxlength="18000"></textarea></label>\n    <div class="span2 mail-attachment"><b>PDF-Anhang</b><div id="mailAttachment"></div></div>\n    <p class="span2 muted" id="mailStatus" role="status"></p>\n  </div>\n  <div class="dialog-actions"><button type="button" id="mailCancel" class="secondary">Schließen</button><button type="submit" class="primary" id="mailSend" disabled>Rechnung senden</button></div>\n</form></dialog>\n\n<dialog id="donationDialog"><form id="donationForm" class="dialog-card">\n  <div class="dialog-head"><div><h2 id="donTitle">Spende erfassen</h2><p class="muted">Geld- und Sachspenden getrennt verwalten</p></div><button type="button" class="icon-btn" id="closeDon">×</button></div>\n  <input type="hidden" id="donId">\n  <div class="form-grid">\n    <label class="span2">Spender / Unternehmen (leer = anonym)<input id="donDonor"></label>\n    <label>Kontakt / E-Mail<input id="donContact"></label><label>Adresse<input id="donAddress"></label>\n    <label>Spendenart<select id="donKind"><option>Geldspende</option><option>Sachspende</option></select></label>\n    <label>Verwendungszweck / Aktion<input id="donPurpose" placeholder="z. B. Fahrzeug, Feuerwehrfest"></label>\n    <label><span id="donAmountLabel">Zugesagter Betrag (€)</span><input id="donAmount" type="number" min="0" step="0.01" value="0" required></label>\n    <label id="donReceivedField">Bereits eingegangen (€)<input id="donReceived" type="number" min="0" step="0.01" value="0" required></label>\n    <label id="donItemReceivedField" class="checkbox-line hidden"><input type="checkbox" id="donItemReceived">Sachspende erhalten</label>\n    <label>Letzter Eingang / Übergabe<input id="donDate" type="date"></label><label id="donMethodField">Zahlungsart<select id="donMethod"><option value="">Nicht angegeben</option><option>Überweisung</option><option>Bar</option><option>Pfandspende</option><option>Sonstige</option></select></label>\n    <label class="span2" id="donDescField">Beschreibung<textarea id="donDescription" rows="2"></textarea></label>\n    <label class="checkbox-line"><input id="donThanked" type="checkbox">Dank verschickt</label>\n    <label class="checkbox-line"><input id="donCancelled" type="checkbox">Zusage storniert</label>\n    <label class="span2">Notizen<textarea id="donNotes" rows="3"></textarea></label>\n  </div>\n  <div class="document-actions hidden" id="donDocs"><button type="button" class="secondary" id="donReceipt">Empfangsbestätigung drucken</button></div>\n  <div class="dialog-actions"><span class="spacer"></span><button type="button" class="secondary" id="donCancel">Abbrechen</button><button type="submit" class="primary">Speichern</button></div>\n</form></dialog>\n\n<script src="/app.js?v=2.7.3"></script>\n</body>\n</html>\n'
STYLES_CSS = ':root{--bg:#f5f1eb;--surface:#fffdf9;--surface2:#f0ebe4;--text:#211d1b;--muted:#726a65;--line:#ddd4cb;--accent:#a71d2a;--accent2:#861620;--ok:#2e6b4f;--warn:#9a5b17;--danger:#a71d2a;--shadow:0 16px 42px rgba(45,34,28,.08);font-family:ui-sans-serif,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:var(--text);background:var(--bg)}*{box-sizing:border-box}html,body{margin:0;min-width:320px;min-height:100%;background:var(--bg);color:var(--text)}button,input,select,textarea{font:inherit}.hidden{display:none!important}.card{background:var(--surface);border:1px solid var(--line);border-radius:18px;box-shadow:var(--shadow)}.pad{padding:22px}.eyebrow{text-transform:uppercase;letter-spacing:.12em;font-size:11px;font-weight:800;color:var(--accent);margin:0}.muted{color:var(--muted)}.hint{font-size:.84rem;color:var(--muted);line-height:1.45}.brand-mark{width:52px;height:52px;border-radius:16px;background:var(--accent);color:white;display:grid;place-items:center;font-weight:800;margin-bottom:18px}.brand-mark.small{width:42px;height:42px;border-radius:13px;margin:0}.login-shell{min-height:100vh;display:grid;place-items:center;padding:24px;background:radial-gradient(circle at top left,#f7e7e8 0,transparent 34%),var(--bg)}.login-card{width:min(470px,100%);padding:30px}.login-card h1{font-size:30px;margin:5px 0 8px}.intro{line-height:1.55;margin-bottom:20px}.login-tabs{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:18px}label{display:flex;flex-direction:column;gap:7px;font-size:.9rem;font-weight:700;margin-bottom:14px}input,select,textarea{border:1px solid var(--line);border-radius:12px;padding:11px 12px;background:#fff;color:var(--text);outline:none;min-height:42px}textarea{resize:vertical;line-height:1.4}input:focus,select:focus,textarea:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(167,29,42,.1)}button{border:0;border-radius:11px;padding:10px 14px;font-weight:750;cursor:pointer}.primary{background:var(--accent);color:#fff}.primary:hover{background:var(--accent2)}.secondary{background:#fff;color:var(--accent);border:1px solid var(--accent)}.ghost{background:#332d29;color:#fff}.danger{background:var(--accent);color:#fff}.link-btn{background:transparent;color:var(--accent);padding:6px}.full{width:100%}.compact{padding:7px 10px}.app{min-height:100vh;display:grid;grid-template-columns:250px 1fr}.sidebar{background:#211d1b;color:#fff;padding:28px 18px;display:flex;flex-direction:column;gap:30px;position:sticky;top:0;height:100vh}.sidebar-brand{display:flex;gap:12px;align-items:center;padding:0 8px}.sidebar-brand small{display:block;color:#bdb5b0;margin-top:2px}.sidebar nav{display:flex;flex-direction:column;gap:6px}.nav-btn{text-align:left;background:transparent;color:#cfc7c2;padding:12px 14px;border-radius:12px}.nav-btn.active,.nav-btn:hover{background:var(--accent);color:#fff}.sidebar-bottom{margin-top:auto;border-top:1px solid #3a3430;padding:18px 8px 2px;display:grid;gap:8px}.sidebar-bottom small{color:#cfc7c2}.main{min-width:0}.topbar{padding:30px 34px 20px;display:flex;align-items:flex-end;justify-content:space-between;gap:20px}.topbar h1{font-size:30px;margin:2px 0 0}.top-actions{display:flex;gap:10px;align-items:center}.top-actions select{width:126px}.mobile-nav{display:none}.view{padding:12px 34px 42px}.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin:8px 0 18px}.stat{padding:19px}.stat span,.stat small{display:block;color:var(--muted);font-size:12px}.stat strong{display:block;font-size:23px;margin:3px 0}.grid2{display:grid;grid-template-columns:1fr 1.15fr;gap:18px;margin-bottom:18px}.section-head{display:flex;justify-content:space-between;align-items:center}.section-head h2{font-size:21px;margin:3px 0 18px}.packages{display:grid;gap:14px}.packages div{display:flex;justify-content:space-between;padding:13px 14px;border:1px solid var(--line);border-radius:12px;background:#fff}.status-row{display:grid;grid-template-columns:155px 1fr 34px;gap:10px;align-items:center;margin:12px 0;font-size:.9rem}.bar{height:10px;background:var(--surface2);border-radius:99px;overflow:hidden}.bar>i{display:block;height:100%;background:var(--accent);border-radius:99px}.recent{display:flex;flex-direction:column}.recent-item{border:0;border-bottom:1px solid var(--line);background:transparent;display:grid;grid-template-columns:40px 1fr auto;gap:12px;align-items:center;padding:12px 0;text-align:left;color:var(--text)}.recent-item:last-child{border-bottom:0}.recent-item small{display:block;color:var(--muted);margin-top:2px}.company-bubble{width:40px;height:40px;border-radius:12px;background:var(--surface2);display:grid;place-items:center;font-weight:800}.badge{display:inline-flex;align-items:center;border-radius:99px;padding:5px 9px;background:var(--surface2);font-size:.78rem;font-weight:750}.badge.ok{background:#e6f1eb;color:var(--ok)}.badge.warn{background:#fff0d7;color:var(--warn)}.toolbar{display:flex;gap:10px;padding:12px;margin-bottom:14px;box-shadow:none}.toolbar input{flex:1;min-width:180px}.table-wrap{overflow:auto;box-shadow:none}table{border-collapse:collapse;width:100%;min-width:900px}th,td{text-align:left;padding:13px 14px;border-bottom:1px solid var(--line);font-size:.9rem}th{font-size:.78rem;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);background:var(--surface2)}td small{display:block;color:var(--muted);margin-top:3px}.settings-grid{display:grid;grid-template-columns:1fr 1fr;gap:18px}.row2{display:grid;grid-template-columns:1fr 1fr;gap:12px}.compact-form{align-self:start}.toast{position:fixed;right:18px;top:18px;z-index:2000;background:#211d1b;color:#fff;padding:12px 16px;border-radius:10px;opacity:0;transform:translateY(-8px);pointer-events:none;transition:.2s}.toast.show{opacity:1;transform:translateY(0)}\n/* Sponsor dialog: opaque, readable and iPhone friendly */\ndialog{border:1px solid var(--line);padding:0;border-radius:20px;max-width:700px;width:calc(100% - 24px);max-height:88dvh;background:var(--surface);color:var(--text);box-shadow:0 28px 80px rgba(20,14,12,.32);overflow:auto}dialog::backdrop{background:rgba(18,12,10,.72);backdrop-filter:blur(2px)}.dialog-card{padding:24px;background:var(--surface)}.dialog-head{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;margin-bottom:18px}.dialog-head h2{margin:0}.icon-btn{background:var(--surface2);font-size:26px;line-height:1;padding:5px 10px}.form-grid{display:grid;grid-template-columns:1fr 1fr;gap:0 14px}.span2{grid-column:span 2}.checkbox-line{flex-direction:row;align-items:center;gap:10px;padding-top:28px}.checkbox-line input{width:22px;height:22px}.document-actions{display:flex;gap:8px;padding:16px 0;border-top:1px solid var(--line)}.dialog-actions{display:flex;gap:10px;align-items:center;padding-top:14px;border-top:1px solid var(--line);position:sticky;bottom:0;background:var(--surface);padding-bottom:max(10px,env(safe-area-inset-bottom))}.spacer{flex:1}\n@media(max-width:980px){.app{grid-template-columns:1fr}.sidebar{display:none}.mobile-nav{display:flex;padding:0 20px 14px;gap:6px;overflow:auto}.mobile-nav .nav-btn{white-space:nowrap;color:var(--text);border:1px solid transparent}.mobile-nav .nav-btn.active{background:#f6e3e5;color:var(--accent);border-color:#ecc8cc}.topbar{padding:22px 20px 16px;align-items:flex-start}.view{padding:6px 20px 32px}.stats{grid-template-columns:1fr 1fr}.grid2,.settings-grid{grid-template-columns:1fr}}\n@media(max-width:620px){.topbar{display:grid;padding-left:14px;padding-right:14px}.topbar h1{font-size:25px}.top-actions{width:100%}.top-actions button{flex:1}.mobile-nav{padding-left:14px;padding-right:14px}.view{padding-left:14px;padding-right:14px}.stats{grid-template-columns:1fr}.toolbar{display:grid}.form-grid,.row2{grid-template-columns:1fr}.span2{grid-column:auto}.document-actions{display:grid}.status-row{grid-template-columns:125px 1fr 26px;font-size:.82rem}dialog{position:fixed;inset:auto 0 0 0;margin:0;width:100vw;max-width:none;max-height:88dvh;border-radius:22px 22px 0 0}.dialog-card{padding:20px 16px calc(16px + env(safe-area-inset-bottom))}.dialog-actions{flex-wrap:wrap}.dialog-actions .spacer{display:none}.dialog-actions button{flex:1;min-width:105px}.recent-item{grid-template-columns:38px 1fr}.recent-item .badge{grid-column:2;justify-self:start}}\n/* V2: finanzielle Übersicht und Spenden */\n:root{--bg:#f4f6f8;--surface:#fff;--surface2:#eef1f4;--text:#202630;--muted:#636c79;--line:#e1e5eb;--accent:#a71d2a;--shadow:0 6px 26px rgba(30,40,55,.055)}\n.sidebar{background:#20252d}.sidebar-bottom{border-color:#3a424c}.sidebar-brand small{color:#c3cbd6}.ghost{background:#303946}.card{border-radius:14px}.topbar{align-items:center}.finance-hero{display:flex;align-items:center;justify-content:space-between;gap:24px;padding:25px 28px;background:#282f39;color:#fff;border:0;margin:8px 0 18px;min-height:145px}.finance-hero>div:first-child{min-width:210px}.finance-hero span,.finance-hero small{display:block;color:#cad2dc;font-size:13px}.finance-hero strong{display:block;font-size:clamp(28px,4vw,47px);letter-spacing:-.04em;margin:4px 0;font-weight:800;font-variant-numeric:tabular-nums}.hero-breakdown{display:grid;grid-template-columns:repeat(3,minmax(100px,1fr));gap:16px;flex:1;max-width:55%}.hero-breakdown>div{background:#363e4a;border-radius:10px;padding:14px}.hero-breakdown b{display:block;margin-top:8px;font-size:17px;font-variant-numeric:tabular-nums}.stats{margin-bottom:14px}.stat strong{font-variant-numeric:tabular-nums}.top-actions{flex-wrap:wrap;justify-content:flex-end}.top-actions select{width:auto}.toolbar{flex-wrap:wrap}.checklist{margin:10px 0 16px;padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:var(--bg)}.check-item{flex-direction:row;align-items:center;font-weight:500;margin:0;padding:5px 0;gap:10px}.check-item input{width:20px;height:20px;min-height:20px;accent-color:var(--accent);flex:none}.task-row{grid-template-columns:1fr auto}.task-row small{max-width:330px;line-height:1.45}.checkbox-line input{min-height:22px;accent-color:var(--accent)}.donation-table{min-width:760px}\n@media(max-width:980px){.hero-breakdown{max-width:100%}.finance-hero{align-items:stretch;flex-direction:column}.topbar{align-items:flex-start}}\n@media(max-width:620px){.finance-hero{padding:20px;gap:16px}.hero-breakdown{grid-template-columns:1fr 1fr}.hero-breakdown>div:last-child{grid-column:span 2}.stats{grid-template-columns:1fr 1fr;gap:8px}.stat{padding:13px;min-width:0}.stat strong{font-size:19px;overflow-wrap:anywhere}.top-actions{justify-content:flex-start}.top-actions button{white-space:nowrap;min-width:83px}.task-row{grid-template-columns:1fr auto}.task-row .badge{grid-column:auto;justify-self:end}.mobile-nav .nav-btn{padding:10px 11px}}\n\n.annual-actions{display:flex;justify-content:flex-end;margin-bottom:12px}.mobile-logout{margin-left:auto}.hero-breakdown b{overflow-wrap:anywhere}.top-actions button{min-height:42px}\n\n.update-card{margin-bottom:18px}.update-card .section-head h2{margin-bottom:4px}.update-card .section-head p{margin:0 0 15px;line-height:1.45;font-size:13px}.update-versions{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-bottom:12px}.update-versions>div{padding:14px;border:1px solid var(--line);border-radius:11px;background:var(--bg)}.update-versions small,.update-versions strong{display:block}.update-versions small{font-size:12px;color:var(--muted)}.update-versions strong{margin-top:5px;font-size:20px}.update-copy{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:8px;align-items:start}.update-copy textarea{width:100%;font:13px/1.5 monospace;overflow-wrap:anywhere;resize:vertical}.update-history-entry{border-top:1px solid var(--line);padding:13px 0}.update-history-entry ul{padding-left:20px;margin:6px 0}.update-history-entry li{margin:3px 0;line-height:1.45}.update-history-entry small{color:var(--muted);margin-left:8px}.update-history-entry .badge{margin-left:8px}@media(max-width:620px){.update-card .section-head{flex-wrap:wrap;gap:6px}.update-copy{grid-template-columns:minmax(0,1fr)}.update-copy textarea{font-size:16px}.update-card #checkUpdate{width:100%}}\n/* Sponsor overview: responsive native disclosure rows, no horizontal table. */\n.sponsor-list{width:100%;min-width:0;max-width:100%;box-shadow:none;border-radius:14px}\n.sponsor-entry{min-width:0;max-width:100%;border-bottom:1px solid var(--line)}\n.sponsor-entry:last-child{border-bottom:0}\n.sponsor-summary{list-style:none;display:grid;grid-template-columns:minmax(0,1fr) 18px;gap:12px;align-items:center;padding:15px 18px;min-height:68px;cursor:pointer;min-width:0;max-width:100%;border-radius:8px}\n.sponsor-summary::-webkit-details-marker{display:none}\n.sponsor-summary::marker{content:""}\n.sponsor-summary:hover{background:#f8f9fa}\n.sponsor-summary:focus-visible{outline:2px solid var(--accent);outline-offset:-3px}\n.sponsor-summary-main{display:flex;flex-direction:column;gap:6px;min-width:0}\n.sponsor-name{font-weight:750;font-size:1rem;line-height:1.35;overflow-wrap:anywhere}\n.sponsor-meta{display:flex;gap:5px 8px;align-items:center;flex-wrap:wrap;font-size:.81rem;line-height:1.4;color:var(--muted);min-width:0}\n.sponsor-package,.sponsor-price{font-weight:600;white-space:nowrap;max-width:100%;overflow-wrap:normal}\n.sponsor-price{font-variant-numeric:tabular-nums}\n.sponsor-payment{font-size:.72rem;padding:3px 8px;white-space:nowrap}\n.sponsor-chevron{width:9px;height:9px;border-right:2px solid var(--muted);border-bottom:2px solid var(--muted);transform:rotate(45deg);justify-self:center;align-self:center;margin-top:-4px}\n.sponsor-entry[open]>.sponsor-summary{background:#f8f9fa;border-radius:13px 13px 0 0}\n.sponsor-entry[open] .sponsor-chevron{transform:rotate(225deg);margin-top:4px}\n.sponsor-expanded{border-top:1px solid var(--line);padding:16px 18px 18px;background:var(--surface);min-width:0;max-width:100%}\n.sponsor-entry:last-child .sponsor-expanded{border-radius:0 0 13px 13px}\n.sponsor-detail-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}\n.sponsor-panel{min-width:0;border:1px solid var(--line);border-radius:11px;padding:13px;background:var(--bg)}\n.sponsor-panel-wide{grid-column:1/-1}\n.sponsor-panel h3{margin:0 0 9px;font-size:.86rem}\n.sponsor-panel dl{margin:0;display:grid;gap:9px}\n.sponsor-fact{min-width:0}\n.sponsor-fact dt{font-size:.75rem;color:var(--muted);line-height:1.35}\n.sponsor-fact dd{margin:2px 0 0;font-size:.9rem;line-height:1.45;overflow-wrap:anywhere;white-space:pre-wrap}\n.sponsor-panel .hint{margin:0}\n.sponsor-panel-heading{display:flex;flex-wrap:wrap;gap:8px;justify-content:space-between;align-items:center;margin-bottom:8px}\n.sponsor-panel-heading h3{margin:0}\n.sponsor-benefits{list-style:none;margin:0;padding:0;display:grid;gap:7px}\n.sponsor-benefits li{display:grid;grid-template-columns:18px minmax(0,1fr);gap:7px;align-items:start;font-size:.88rem;line-height:1.4;overflow-wrap:anywhere}\n.sponsor-benefit-mark{font-weight:750;color:var(--muted)}\n.sponsor-benefit-mark.done{color:var(--ok)}\n.sponsor-note{margin:0;white-space:pre-wrap;font-size:.9rem;line-height:1.5;overflow-wrap:anywhere}\n.sponsor-detail-actions{display:flex;justify-content:flex-end;margin-top:12px}\n.sponsor-detail-actions button{min-height:44px}\n.sponsor-empty{margin:0;padding:18px}\n@media(max-width:620px){\n  .sponsor-summary{padding:13px 14px;min-height:66px;gap:8px}\n  .sponsor-expanded{padding:12px}\n  .sponsor-detail-grid{grid-template-columns:minmax(0,1fr);gap:9px}\n  .sponsor-detail-actions button{width:100%}\n}\n\n/* Compact sponsor filters and overflow actions. */\n#sponsorsView .sponsor-toolbar{display:grid;grid-template-columns:minmax(0,1fr) minmax(130px,190px) 44px;align-items:center;gap:8px;padding:10px;overflow:visible}\n.sponsor-toolbar input,.sponsor-toolbar select{width:100%;min-width:0;max-width:100%;min-height:44px}\n.sponsor-tools{position:relative;min-width:0}\n.sponsor-tools>summary{list-style:none;display:grid;place-items:center;min-height:44px;width:44px;border:1px solid var(--line);border-radius:11px;background:var(--surface);color:var(--accent);font-size:27px;font-weight:700;line-height:1;cursor:pointer}\n.sponsor-tools>summary::-webkit-details-marker{display:none}\n.sponsor-tools>summary::marker{content:""}\n.sponsor-tools>summary:focus-visible{outline:2px solid var(--accent);outline-offset:2px}\n.sponsor-tools[open]>summary{background:#f6e3e5;border-color:#ecc8cc}\n.sponsor-tools-panel{position:absolute;z-index:20;right:0;top:calc(100% + 6px);width:210px;max-width:calc(100vw - 48px);background:var(--surface);border:1px solid var(--line);border-radius:11px;box-shadow:0 10px 24px rgba(30,40,55,.15);overflow:hidden}\n.sponsor-tools-panel button{display:block;width:100%;text-align:left;white-space:normal;min-height:44px;padding:12px 14px;border:0;border-radius:0;background:var(--surface);color:var(--text);font-size:.87rem;font-weight:600;overflow-wrap:anywhere}\n.sponsor-tools-panel button+button{border-top:1px solid var(--line)}\n.sponsor-tools-panel button:hover,.sponsor-tools-panel button:focus-visible{background:var(--surface2)}\n@media(max-width:620px){\n  #sponsorsView .sponsor-toolbar{grid-template-columns:minmax(0,1fr) 44px}\n  .sponsor-toolbar #searchInput{grid-column:1/-1}\n}\n\n/* Annual festival editor and selectable benefit catalogue. */\n.festival-form{display:grid;gap:14px;min-width:0}\n.festival-form h2{margin:0 0 10px;font-size:1.13rem}\n.festival-form .section-head{margin-bottom:10px}\n.festival-form .form-grid>*,.festival-form label,.festival-form input,.festival-form textarea,.festival-form select{min-width:0;max-width:100%}\n.festival-form input[type=date],.festival-form input[type=time],#sponsorDialog input[type=date]{-webkit-appearance:none;appearance:none;min-width:0;max-width:100%;width:100%;min-height:44px}\n.festival-copy{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:end;gap:8px;margin-top:18px}\n.festival-copy button,.festival-add button{min-height:44px;white-space:normal}\n.festival-add{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:8px;margin-top:10px}\n.festival-add input{width:100%;min-width:0}\n.festival-catalog{display:grid;gap:1px;border:1px solid var(--line);border-radius:11px;background:var(--line);overflow:hidden}\n.fest-catalog-row{display:grid;grid-template-columns:minmax(0,1fr) 44px;align-items:center;gap:8px;padding:5px 10px;background:var(--surface2)}\n.fest-catalog-row span{overflow-wrap:anywhere;line-height:1.4;font-size:.92rem}\n.fest-remove{border:0;background:transparent;color:var(--accent);font-size:1.35rem;min-height:44px;width:44px;padding:0}\n.festival-packages{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}\n.festival-package{padding:14px;border:1px solid var(--line);border-radius:12px;min-width:0;background:var(--bg)}\n.festival-package h3{margin:0 0 9px;font-size:1.05rem}\n.festival-package .checklist{background:var(--surface);padding:9px}\n.festival-package .check-item,.sponsor-choice-list .check-item{min-height:42px}\n.festival-package .check-item span,.sponsor-choice-list .check-item span,#benefitChecks .check-item span{min-width:0;overflow-wrap:anywhere}\n.festival-package .check-item input,.sponsor-choice-list .check-item input,#benefitChecks .check-item input{width:20px;height:20px;flex-shrink:0;accent-color:var(--accent)}\n.fest-price-label{display:block;margin-bottom:12px}\n.festival-save{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}\n.festival-save .hint{margin:0}\n.sponsor-choice-heading{margin:0 0 8px}\n.sponsor-choice-heading .hint{margin:6px 0 0;font-weight:400}\n.sponsor-choice-list small{display:block;font-weight:400;color:var(--muted);font-size:.72rem}\n.mobile-logout-settings{display:none;margin-top:15px}\n@media(max-width:980px){.festival-packages{grid-template-columns:1fr}.mobile-logout-settings{display:block}}\n@media(max-width:620px){\n .festival-form .pad{padding:14px}\n .festival-copy,.festival-add{grid-template-columns:minmax(0,1fr)}\n .festival-copy button,.festival-add button,.festival-save button{width:100%}\n .festival-save button{white-space:normal}\n .mobile-nav .nav-btn[data-view=festival]{font-size:clamp(11px,3vw,14px)}\n}\n\n.year-loading .view{pointer-events:none;opacity:.65}.festival-saving{pointer-events:none;opacity:.75}\n#sponsorDialog .form-grid>label{min-width:0;max-width:100%}\n\n/* Private sponsor artwork and the responsive production checklist. */\n#tasksView .work-card{margin-bottom:18px;min-width:0}\n.work-card .section-head{margin-bottom:10px}\n.work-card .section-head h2{margin-bottom:5px}\n.work-card .section-head p{margin:0}\n.work-controls{display:grid;grid-template-columns:minmax(0,1.3fr) repeat(2,minmax(0,1fr));align-items:end;gap:8px;margin-bottom:12px}\n.work-controls>label{min-width:0;margin:0}\n.work-controls select{width:100%;min-width:0;max-width:100%;min-height:44px}\n.work-check{display:flex;flex-direction:row;align-items:center;gap:9px;min-height:42px;font-size:.88rem;margin:0;line-height:1.35;cursor:pointer}\n.work-check input[type=checkbox]{width:21px;height:21px;min-width:21px;min-height:21px;flex:none;accent-color:var(--accent)}\n.work-progress{padding:12px 0}\n.work-progress>div:first-child{display:flex;gap:6px 12px;flex-wrap:wrap;justify-content:space-between;font-size:.85rem}\n#workMissingLogos{color:var(--muted)}\n.work-track{height:8px;background:var(--surface2);border-radius:8px;overflow:hidden;margin-top:8px}\n.work-track i{display:block;height:100%;width:0;background:var(--ok);border-radius:8px}\n.work-rows{display:grid;min-width:0;border:1px solid var(--line);border-radius:12px;overflow:hidden}\n.work-row{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:8px;align-items:center;padding:12px;border-bottom:1px solid var(--line);min-width:0}\n.work-row:last-child{border-bottom:0}\n.work-row.done{background:#f2f8f4}\n.work-sponsor{display:flex;gap:12px;align-items:center;min-width:0;cursor:pointer;margin:0}\n.work-sponsor input[type=checkbox]{width:24px;height:24px;min-width:24px;min-height:24px;flex:none;accent-color:var(--accent)}\n.work-sponsor>span{display:flex;flex-direction:column;gap:4px;min-width:0}\n.work-sponsor b{font-size:.94rem;overflow-wrap:anywhere;line-height:1.35}\n.work-sponsor small{font-weight:400;color:var(--muted);font-size:.75rem;line-height:1.35;overflow-wrap:anywhere}\n.work-row-end{min-width:0;display:flex;flex-direction:column;align-items:flex-end;gap:5px}\n.logo-label{font-size:.74rem;white-space:nowrap;font-weight:600;color:var(--muted)}\n.logo-label.ok{color:var(--ok)}\n.logo-label.missing{color:var(--accent)}\n.logo-download{font-size:.8rem;color:var(--accent);font-weight:650;overflow-wrap:anywhere;text-decoration:underline;text-underline-offset:2px;max-width:100%}\n.work-row-end .logo-download{min-height:36px;display:flex;align-items:center;text-align:right}\n.work-empty{margin:0;padding:16px;line-height:1.4;font-size:.88rem}\n.logo-editor{min-width:0;border:1px solid var(--line);border-radius:12px;background:var(--bg);padding:13px;margin:6px 0 15px}\n.logo-editor>b{display:block;margin-bottom:4px}\n.logo-editor label{margin-bottom:6px}\n.logo-editor .hint{margin:8px 0 0}\n.logo-editor input[type=file]{width:100%;max-width:100%;min-width:0;padding:9px;font-size:.85rem;background:var(--surface);overflow:hidden}\n.logo-editor input::file-selector-button{border:1px solid var(--line);border-radius:6px;background:var(--surface2);padding:7px;margin-right:8px;color:var(--text);font:inherit}\n.logo-stored{display:flex;gap:8px;justify-content:space-between;align-items:center;flex-wrap:wrap;padding:6px 0}\n.logo-stored>*{min-width:0;max-width:100%;overflow-wrap:anywhere}\n.logo-stored button{min-height:40px}\n.sponsor-panel .logo-download{display:inline-block;margin-top:8px}\n@media(max-width:720px){.work-controls{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}.work-controls>label:first-child{grid-column:1/-1}}\n@media(max-width:440px){.work-row{grid-template-columns:minmax(0,1fr);gap:2px}.work-row-end{padding-left:36px;flex-direction:row;align-items:center;justify-content:space-between;flex-wrap:wrap}.work-row-end .logo-download{min-height:32px;text-align:left}.work-controls .work-check{font-size:.8rem;min-height:40px}}\n\n.invoice-layout-card{margin-bottom:18px;min-width:0}\n.invoice-layout-card>summary{display:flex;flex-direction:column;gap:3px;cursor:pointer;list-style:none;padding-right:25px;position:relative}\n.invoice-layout-card>summary::-webkit-details-marker{display:none}\n.invoice-layout-card>summary::after{content:"";position:absolute;right:3px;top:8px;width:9px;height:9px;border-right:2px solid var(--muted);border-bottom:2px solid var(--muted);transform:rotate(45deg)}\n.invoice-layout-card[open]>summary::after{transform:rotate(225deg);top:13px}\n.invoice-layout-card>summary b{font-size:1.05rem}\n.invoice-layout-card>summary span{font-size:.84rem;color:var(--muted)}\n.invoice-layout-card form{margin-top:16px;min-width:0}\n.invoice-layout-card form label,.invoice-layout-card input,.invoice-layout-card textarea{min-width:0;max-width:100%}\n.layout-import{border:1px solid var(--line);border-radius:11px;background:var(--bg);padding:12px;margin-bottom:15px}\n.layout-import label{margin:0}\n.layout-import p{margin:8px 0 0}\n.invoice-artwork{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-top:8px}\n.invoice-art-item{border:1px solid var(--line);border-radius:11px;padding:12px;min-width:0;background:var(--bg)}\n.invoice-art-item>b{display:block;margin-bottom:8px}\n.invoice-art-preview{width:auto;height:auto;max-width:100%;max-height:105px;background:white;object-fit:contain;display:block;margin-bottom:8px}\n.invoice-art-item input[type=file],.layout-import input[type=file]{font-size:.84rem;width:100%;overflow:hidden;background:var(--surface)}\n.invoice-art-item input::file-selector-button,.layout-import input::file-selector-button{border:1px solid var(--line);border-radius:6px;padding:7px;background:var(--surface2);color:var(--text);font:inherit}\n.invoice-art-item button{min-height:40px}\n@media(max-width:620px){.invoice-artwork{grid-template-columns:minmax(0,1fr)}.invoice-layout-card #invSave{width:100%;white-space:normal}}\n\n/* Invoice preview: persistent controls outside the PDF/HTML document. */\n#invoicePreviewDialog{position:fixed;inset:0;max-width:980px;width:calc(100% - 24px);height:92dvh;max-height:92dvh;margin:auto;overflow:hidden;padding:0;border-radius:16px}\n#invoicePreviewDialog[open]{display:flex;flex-direction:column}\n.invoice-preview-toolbar{display:flex;align-items:center;gap:12px;padding:12px 16px;border-bottom:1px solid var(--line);background:var(--surface);flex:0 0 auto;min-width:0}\n.invoice-preview-heading{min-width:0;flex:1}\n.invoice-preview-heading h2{margin:0;font-size:1.15rem}\n.invoice-preview-heading p{margin:3px 0 0;font-size:.82rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}\n.invoice-preview-toolbar .secondary{white-space:nowrap;flex:none;text-decoration:none;padding:10px 12px;border:1px solid var(--line);border-radius:8px;font-size:.88rem;color:var(--text);background:var(--surface);font-weight:600}\n.invoice-preview-toolbar .invoice-close{flex:none;display:flex;align-items:center;justify-content:center;min-width:44px;width:44px;height:44px;border-radius:10px;font-size:32px;line-height:1;border:1px solid var(--line)}\n#invoicePreviewFrame{display:block;flex:1;min-height:0;width:100%;border:0;background:#fff}\n#invoicePreviewFrame.hidden,#invoicePreviewDialog .hidden{display:none!important}\n#invoicePreviewLoading{flex:1;display:grid;place-items:center;padding:20px;text-align:center;color:var(--muted)}\n@media(max-width:620px){\n#invoicePreviewDialog{inset:0;width:100%;max-width:100%;height:100dvh;max-height:100dvh;margin:0;border:0;border-radius:0}\n.invoice-preview-toolbar{gap:8px;padding:10px 12px;padding-top:max(10px,env(safe-area-inset-top))}\n.invoice-preview-heading h2{font-size:1rem}\n.invoice-preview-toolbar .secondary{padding:10px 8px;font-size:.8rem}\n#invoicePreviewFrame{padding-bottom:env(safe-area-inset-bottom)}\n}\n\n/* The native PDF viewer on iOS crops embedded A4 pages. Use a fitted image\n   of the actual server-generated PDF, with explicit zoom and page controls. */\n.invoice-preview-toolbar .invoice-close{color:var(--text);-webkit-tap-highlight-color:transparent}\n.invoice-zoom-toolbar{flex:0 0 auto;display:flex;align-items:center;justify-content:space-between;gap:6px;padding:7px 12px;border-bottom:1px solid var(--line);background:var(--surface);min-width:0;flex-wrap:wrap}\n.invoice-zoom-group,.invoice-page-controls{display:flex;align-items:center;gap:6px}\n.invoice-zoom-toolbar button{min-width:40px;min-height:36px;padding:6px 10px;font-size:.85rem;line-height:1;font-weight:600;white-space:nowrap}\n.invoice-zoom-toolbar button:disabled{opacity:.42}\n.invoice-page-controls span{font-size:.8rem;white-space:nowrap}\n#invoicePreviewScroll{flex:1;min-width:0;min-height:0;width:100%;overflow:auto;overscroll-behavior:contain;background:#e8ebee;-webkit-overflow-scrolling:touch}\n#invoicePreviewCanvas{display:grid;place-items:center;min-width:100%;min-height:100%;width:max-content;padding:8px;box-sizing:border-box}\n#invoicePreviewImage{display:block;max-width:none;max-height:none;object-fit:contain;background:#fff;box-shadow:0 1px 5px #0002;user-select:none;-webkit-user-drag:none}\n@media(max-width:620px){\n.invoice-zoom-toolbar{padding:5px 10px;gap:4px}\n.invoice-zoom-toolbar button{min-height:38px;min-width:42px}\n#invoicePreviewScroll{margin-bottom:env(safe-area-inset-bottom)}\n}\n\n/* Compact nested dialog for adding an individual sponsor benefit. */\n#spAddBenefit{margin-top:10px;width:100%;min-height:44px}\n#extraBenefitDialog{width:calc(100% - 32px);max-width:440px;max-height:85dvh;border-radius:20px;margin:auto;inset:0}\n#extraBenefitDialog .dialog-card{padding:20px}\n#extraBenefitDialog .dialog-actions{position:static;margin-top:18px}\n#extraBenefitDialog .dialog-actions button{flex:1}\n#extraBenefitDialog input{width:100%;min-width:0}\n.payment-date-hint{display:block;margin:4px 0 0;font-weight:400}\n\n.brand-home{display:block;border:0;background:transparent;padding:0;margin:0 0 10px;max-width:180px}.brand-home img{display:block;max-width:100%;max-height:75px;object-fit:contain}\n.package-heading{display:flex;align-items:center;justify-content:space-between;gap:8px}.package-heading h3{overflow-wrap:anywhere;min-width:0}.benefit-description{padding:8px 10px;margin-bottom:8px}.benefit-description summary{cursor:pointer;color:var(--muted);font-size:.9rem}.example-image{max-width:100%;max-height:160px;display:block;margin:8px 0}.form-error{color:#a71d2a;background:#ffe8e8;border:1px solid #d88;border-radius:8px;padding:12px;font-weight:600}.festival-form :disabled{opacity:.7}.brand-home.hidden{display:none}\n\n.comparison-card{margin-bottom:16px;min-width:0}.comparison-heading{align-items:flex-start;gap:12px;flex-wrap:wrap}.comparison-heading label{min-width:0;max-width:100%;margin:0}.comparison-heading select{min-width:0;width:100%}.comparison-summary{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin:14px 0}.comparison-summary>div{background:var(--surface2);border:1px solid var(--line);border-radius:12px;padding:12px;min-width:0}.comparison-summary span{font-size:.8rem;color:var(--muted);display:block}.comparison-summary strong{display:block;color:var(--text);font-size:clamp(.95rem,4vw,1.35rem);margin-top:5px;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}.comparison-legend{display:flex;flex-wrap:wrap;gap:8px 14px;margin:14px 0;font-size:.81rem}.comparison-legend span{display:inline-flex;align-items:center;gap:6px}.comparison-legend i{width:11px;height:11px;border-radius:3px;display:inline-block}.comparison-track{display:flex;border-radius:8px;height:22px;overflow:hidden;background:var(--surface2)}.comparison-bar.sponsor{background:#a71d2a}.comparison-bar.donation{background:#57876a}.comparison-bar.incident{background:#527ca5}.comparison-chart{display:grid;gap:16px;margin:14px 0 24px}.comparison-row{min-width:0}.comparison-row>div:first-child{display:flex;justify-content:space-between;font-size:.9rem;gap:6px;margin-bottom:5px}.year-detail,.historical-offer details{border:1px solid var(--line);border-radius:12px;margin:8px 0;overflow:hidden}.year-detail summary{cursor:pointer;display:flex;justify-content:space-between;align-items:center;gap:8px;padding:12px;list-style:none}.year-detail summary span:last-child{text-align:right}.year-detail summary small{display:block;font-size:.74rem;color:var(--muted);margin-top:3px}.year-detail summary .positive{color:var(--ok)}.year-detail summary .negative{color:var(--accent)}.year-values{padding:0 12px}.year-values>div{display:flex;justify-content:space-between;gap:8px;padding:8px 0;border-top:1px solid var(--line);font-size:.87rem}.year-values b{flex-shrink:0}.archive-link{display:block;padding:10px 12px;color:var(--accent);font-weight:600;overflow-wrap:anywhere}.year-open{margin:8px 12px 12px}.historical-offer{border-top:1px solid var(--line);margin-top:14px;padding-top:14px}.historical-offer summary{padding:10px;cursor:pointer}.historical-offer ul{padding:0 14px 0 32px}.historical-offer h3{margin-top:0}\n\n.reader-shell{max-width:920px;margin:0 auto;padding:24px 16px 48px;display:grid;gap:14px;min-width:0}\n.reader-head{display:flex;align-items:center;justify-content:space-between;gap:12px}.reader-head h1{font-size:clamp(22px,5vw,32px);margin:6px 0}\n.reader-tabs{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}\n.reader-shell .card{min-width:0;overflow-wrap:anywhere}.reader-shell h2{margin-bottom:8px}.reader-shell .comparison-row{width:100%}\n.reader-year-row{border-bottom:1px solid #dfe3e8;padding:12px 0}.reader-year-row:last-child{border-bottom:0}\n.reader-year-header{display:flex;justify-content:space-between;gap:10px;align-items:center}\n.reader-year-amounts{display:flex;flex-wrap:wrap;gap:5px 16px;font-size:13px;color:#626c7a;margin-top:8px}\n.reader-bar{display:flex;height:12px;background:#edf0f3;border-radius:8px;overflow:hidden;margin:8px 0}.reader-bar span:first-child{background:#a71d2a}.reader-bar span:nth-child(2){background:#607eaa}\n.reader-sponsor{border-bottom:1px solid #dfe3e8;padding:14px 0}.reader-sponsor:last-child{border-bottom:0}\n.reader-sponsor h3{margin:0 0 4px;font-size:16px}.reader-sponsor .reader-year-amounts{font-size:14px;justify-content:space-between}\n.reader-sponsor .reader-year-amounts b{display:block;color:#202630;font-size:16px}\n.reader-shell form{display:grid;gap:10px;margin-top:12px}\n'
APP_JS = 'const $ = s => document.querySelector(s);\nconst $$ = s => [...document.querySelectorAll(s)];\nconst orderedPackages=p=>["Bronze","Silber","Gold"].filter(k=>p[k]).map(k=>[k,p[k]]);\nconst state = {incidents:[], user:null, sponsors:[], donations:[], settings:{}, fest:null, festSaved:false, years:[], yearLoading:false, packages:{Bronze:125,Silber:150,Gold:300}, benefits:{}, statuses:[], year:new Date().getFullYear(), view:\'dashboard\' };\nconst confirmedStatuses=new Set([\'Zugesagt\',\'Rechnung erstellt\',\'Rechnung versendet\',\'Bezahlt\',\'Abgeschlossen\']);\nconst isConfirmed=s=>confirmedStatuses.has(s.status);\nconst statusTone=s=>({\'Noch nicht angefragt\':\'neutral\',\'Angefragt\':\'blue\',\'Zugesagt\':\'purple\',\'Rechnung erstellt\':\'orange\',\'Rechnung versendet\':\'yellow\',\'Bezahlt\':\'ok\',\'Abgeschlossen\':\'done\',\'Abgesagt\':\'danger\'}[s]||\'neutral\');\nconst isOverdue=s=>isConfirmed(s)&&missing(s)>0&&!!s.due_date&&s.due_date<localDate();\nconst euro = n => new Intl.NumberFormat(\'de-AT\',{style:\'currency\',currency:\'EUR\'}).format(Number(n||0));\nconst esc = s => String(s??\'\').replace(/[&<>\'"]/g,c=>({\'&\':\'&amp;\',\'<\':\'&lt;\',\'>\':\'&gt;\',"\'":\'&#39;\',\'"\':\'&quot;\'}[c]));\nfunction toast(msg){const el=$(\'#toast\');el.textContent=msg;el.classList.add(\'show\');setTimeout(()=>el.classList.remove(\'show\'),2800)}\nasync function api(url,opts={}){opts.credentials=\'same-origin\';if(opts.body && !(opts.body instanceof FormData))opts.headers={...(opts.headers||{}),\'Content-Type\':\'application/json\'};const r=await fetch(url,opts);let data={};try{data=await r.json()}catch{}if(!r.ok)throw new Error(data.error||`Fehler ${r.status}`);return data}\nfunction showLogin(){ $(\'#readerView\').classList.add(\'hidden\'); $(\'#readerYearsContent\').replaceChildren(); $(\'#readerSponsorsContent\').replaceChildren(); $(\'#loginView\').classList.remove(\'hidden\'); $(\'#appView\').classList.add(\'hidden\'); }\nfunction showApp(){ $(\'#loginView\').classList.add(\'hidden\'); $(\'#appView\').classList.remove(\'hidden\'); $(\'#userName\').textContent=state.user.display_name+\' · \'+memberRoleLabel(state.user.role);$(\'#membersCard\').classList.toggle(\'hidden\',state.user.role!==\'admin\');$(\'#memberForm\').classList.add(\'hidden\');$(\'#memberPassword\').value=\'\';$(\'#memberList\').replaceChildren(); }\nfunction setAuthMode(mode){$(\'#loginForm\').classList.toggle(\'hidden\',mode!==\'login\');$(\'#registerForm\').classList.toggle(\'hidden\',mode!==\'register\');$(\'#showLogin\').className=mode===\'login\'?\'primary\':\'secondary\';$(\'#showRegister\').className=mode===\'register\'?\'primary\':\'secondary\'}\nasync function boot(){try{const me=await api(\'/api/me\');if(!me.user)return showLogin();state.user=me.user;if(isReader()){await showReader();return}showApp();await loadBase()}catch{showLogin()}}\nfunction applyFest(data){\n  state.fest=data.config;state.festSaved=data.saved;state.overview=data.overview||{locked:false,revisions:[]};\n  state.packages=Object.fromEntries(orderedPackages(data.config.packages).map(([name,p])=>[name,p.amount]));\n  state.benefits=Object.fromEntries(orderedPackages(data.config.packages).map(([name,p])=>[name,p.benefits.join(\'\\n\')]));\n  state.catalog=data.config.catalog;state.labels=Object.fromEntries(orderedPackages(data.config.packages).map(([name,p])=>[name,p.label||name]));$(\'#spPackage\').innerHTML=\'<option value="">Noch kein Paket gewählt</option>\'+Object.keys(state.packages).map(x=>\'<option value="\'+esc(x)+\'">\'+esc(state.labels[x])+\'</option>\').join(\'\');\n  $(\'#dashboardPackages\').innerHTML=Object.entries(state.packages).map(([name,price])=>`<div><b>${esc(state.labels[name]||name)}</b><span>${esc(euro(price))}</span></div>`).join(\'\');\n  if(data.config.main_enabled)$(\'#dashboardPackages\').insertAdjacentHTML(\'beforeend\',`<div><b>Zusatz Hauptsponsor</b><span>+ ${esc(euro(data.config.main_surcharge))}</span></div>`);\n  updateEventTitle();\n}\nfunction updateEventTitle(){\n  $(\'#pageSub\').textContent=\'FFNDF – FINANZMANAGEMENT\';\n}\nasync function loadBase(){\n  const year=state.year;\n  const [f,p,s,y]=await Promise.all([api(\'/api/fest/\'+year),api(\'/api/packages?year=\'+year),api(\'/api/settings\'),api(\'/api/years\')]);\n  if(year!==state.year)return;\n  state.statuses=p.statuses;state.settings=s.settings;state.years=y.years;applyFest(f);\n  const ys=new Set([year,...y.years]);\n  $(\'#yearSelect\').innerHTML=[...ys].sort((a,b)=>b-a).map(v=>`<option ${v==year?\'selected\':\'\'}>${v}</option>`).join(\'\');\n  const oldFilter=$(\'#statusFilter\').value;\n  $(\'#statusFilter\').innerHTML=\'<option value="">Alle Status</option>\'+state.statuses.map(v=>`<option>${esc(v)}</option>`).join(\'\');\n  $(\'#statusFilter\').value=oldFilter;\n  $(\'#spStatus\').innerHTML=state.statuses.map(v=>`<option>${esc(v)}</option>`).join(\'\');\n  fillSettings();$(\'#brandLogo\').onload=()=>$(\'#brandHome\').classList.remove(\'hidden\');$(\'#brandLogo\').onerror=()=>$(\'#brandHome\').classList.add(\'hidden\');$(\'#brandLogo\').src=\'/api/brand-logo\';$(\'#archiveCard\').classList.toggle(\'hidden\',state.user?.role!==\'admin\');\n  if(!festDirty||festEditorYear!==year)fillFestival();if(state.view===\'settings\')loadMembers();\n  await refresh();\n}\nasync function switchYear(year,openEditor=false){\n  if(state.yearLoading||festSaving||festCopyBusy){$(\'#yearSelect\').value=state.year;return}\n  if(!Number.isInteger(year)||year<2000||year>2100){$(\'#yearSelect\').value=state.year;return}\n  if(year===state.year){if(openEditor)setView(\'festival\');return}\n  if(festDirty&&!confirm(\'Nicht gespeicherte Fest-Einstellungen verwerfen?\')){$(\'#yearSelect\').value=state.year;return}\n  const previous=state.year;\n  $(\'#planSponsorFilter\').value=\'\';\n  state.yearLoading=true;state.year=year;\n  [\'#yearSelect\',\'#newYear\',\'#addSponsorTop\',\'#addDonationTop\'].forEach(id=>$(id).disabled=true);\n  $(\'.main\').classList.add(\'year-loading\');\n  try{await loadBase();festDirty=false;if(openEditor)setView(\'festival\')}\n  catch(e){state.year=previous;try{await loadBase()}catch{}toast(e.message)}\n  finally{state.yearLoading=false;$(\'.main\').classList.remove(\'year-loading\');[\'#yearSelect\',\'#newYear\',\'#addSponsorTop\',\'#addDonationTop\'].forEach(id=>$(id).disabled=false)}\n}\nasync function refresh(){const year=state.year;const [sp,db,don,inc,pl]=await Promise.all([api(`/api/sponsors?year=${year}`),api(`/api/dashboard?year=${year}`),api(`/api/donations?year=${year}`),api(`/api/incidents?year=${year}`),api(\'/api/sponsor-plan/\'+year)]);if(year!==state.year)return;state.plan=pl.plan;state.sponsors=sp.sponsors;state.donations=don.donations;state.incidents=inc.incidents;state.dashboard=db;renderSponsors();renderDashboard(db);renderDonations();renderFinance(db);renderTasks();incidentList();renderIncidentFinance();renderSponsoringPlan();if(state.view===\'reports\')loadYearComparison()}\nfunction renderDashboard(d){$(\'#statSponsors\').textContent=d.sponsors;$(\'#statPledged\').textContent=euro(d.pledged);$(\'#statPaid\').textContent=euro(d.paid);$(\'#statOpen\').textContent=euro(d.open);const total=Math.max(1,d.sponsors);$(\'#statusBars\').innerHTML=state.statuses.map(st=>{const n=d.by_status[st]||0;return `<button type="button" class="status-row status-link tone-${statusTone(st)}" data-status="${esc(st)}" aria-label="${esc(st)}, ${n} Sponsoren anzeigen"><span>${esc(st)}</span><div class="bar"><i style="width:${(n/total)*100}%"></i></div><b>${n}</b></button>`}).join(\'\');const rec=[...state.sponsors].sort((a,b)=>String(b.updated_at).localeCompare(String(a.updated_at))).slice(0,6);$(\'#recentSponsors\').innerHTML=rec.length?rec.map(s=>`<button class="recent-item" onclick="editSponsor(${s.id})"><span class="company-bubble">${esc(s.company.slice(0,1).toUpperCase())}</span><span><b>${esc(s.company)}</b><small>${esc(s.updated_by||s.contact||\'—\')}</small></span><span class="badge sponsor-stage tone-${statusTone(s.status)}">${esc(s.status)}</span></button>`).join(\'\'):\'<p class="muted">Noch keine Sponsoren eingetragen.</p>\'}\nlet sponsorListYear = null;\nfunction sponsorDate(value){\n  const m=String(value||\'\').match(/^(\\d{4})-(\\d{2})-(\\d{2})$/);\n  return m ? m[3]+\'.\'+m[2]+\'.\'+m[1] : String(value||\'\');\n}\nfunction sponsorFact(label,value){\n  if(value===null||value===undefined||String(value).trim()===\'\')return \'\';\n  return `<div class="sponsor-fact"><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`;\n}\nfunction sponsorEntry(s,isOpen){\n  const received=Number(s.received_amount||0);\n  const payment=s.paid?\'Bezahlt\':received>0?\'Teilzahlung\':\'Offen\';\n  const lines=benefitLines(s.benefits);\n  const completed=s.completed_benefits||[];\n  const contact=[\n    sponsorFact(\'Ansprechpartner\',s.contact),\n    sponsorFact(\'Adresszusatz\',s.address_addition),\n    sponsorFact(\'Adresse\',s.address),\n    sponsorFact(\'Telefon\',s.phone),\n    sponsorFact(\'E-Mail\',s.email)\n  ].join(\'\');\n  const financial=[\n    sponsorFact(\'Status\',s.status),\n    sponsorFact(\'Zahlungseingang\',euro(received)),\n    sponsorFact(\'Offener Betrag\',euro(missing(s))),sponsorFact(\'Naturalvergütung\',s.natural?euro(s.natural_value)+\' · \'+s.natural_description:\'\'),sponsorFact(\'Sponsoringanfrage\',s.request_sent_at?sponsorDate(s.request_sent_at.slice(0,10))+\' · Version \'+s.request_revision:\'\'),\n    sponsorFact(\'Letzter Zahlungseingang\',sponsorDate(s.payment_date)),\n    sponsorFact(\'Fällig am\',sponsorDate(s.due_date)),\n    sponsorFact(\'Interne Rechnungsnummer\',s.invoice_number),\n    sponsorFact(\'Rechnungsdatum\',sponsorDate(s.invoice_date)),\n    sponsorFact(\'Versand vermerkt\',sponsorDate((s.invoice_sent_at||\'\').slice(0,10))),\n    sponsorFact(\'Nachfassen\',s.follow_up_needed?\'Ja\':\'\')\n  ].join(\'\');\n  const advertising=lines.length?`<ul class="sponsor-benefits">${lines.map(x=>`<li><span class="sponsor-benefit-mark ${completed.includes(x)?\'done\':\'\'}" aria-label="${completed.includes(x)?\'Erledigt\':\'Offen\'}">${completed.includes(x)?\'✓\':\'○\'}</span><span>${esc(x)}</span></li>`).join(\'\')}</ul>`:\'<p class="muted hint">Keine Werbeleistungen vereinbart.</p>\';\n  const notes=s.notes&&String(s.notes).trim()?`<section class="sponsor-panel sponsor-panel-wide"><h3>Notizen</h3><p class="sponsor-note">${esc(s.notes)}</p></section>`:\'\';\n  return `<details class="sponsor-entry" name="sponsorAccordion" data-sponsor-id="${Number(s.id)}"${isOpen?\' open\':\'\'}>\n    <summary class="sponsor-summary">\n      <span class="sponsor-summary-main">\n        <span class="sponsor-name">${esc(s.company)}</span>\n        <span class="sponsor-meta"><span class="sponsor-package">${esc(state.labels[s.package]||s.package||\'Kein Paket\')}</span><span aria-hidden="true">·</span><span class="sponsor-price">${esc(euro(s.amount))}</span><span class="badge sponsor-stage tone-${statusTone(s.status)}">${esc(s.status)}</span>${isOverdue(s)?\'<span class="badge overdue">Überfällig</span>\':received>0&&!s.paid?\'<span class="badge warn">Teilzahlung</span>\':\'\'}${s.follow_up_needed?\'<span class="badge warn">Nachfassen</span>\':\'\'}${s.early_invoice?\'<span class="badge warn">Früh abrechnen</span>\':\'\'}${s.plan_excluded?\'<span class="badge overdue">Zahlungsschluss verpasst</span>\':\'\'}${s.main_sponsor?\'<span class="badge warn">Hauptsponsor</span>\':\'\'}${s.natural?\'<span class="badge">Naturalvergütung</span>\':\'\'}</span>\n      </span>\n      <span class="sponsor-chevron" aria-hidden="true"></span>\n    </summary>\n    <div class="sponsor-expanded">\n      <div class="sponsor-detail-grid">\n        <section class="sponsor-panel"><h3>Kontaktdaten</h3>${contact?`<dl>${contact}</dl>`:\'<p class="muted hint">Keine Kontaktdaten hinterlegt.</p>\'}</section>\n        <section class="sponsor-panel"><h3>Status &amp; Zahlung</h3><dl>${financial}</dl></section>\n        <section class="sponsor-panel sponsor-panel-wide"><h3>Logo</h3><span class="logo-label ${s.logo_received?\'ok\':\'missing\'}">${s.logo_received?\'✓ Logo vorhanden\':\'Logo fehlt\'}</span> <span class="badge">${s.logo_confirmed?\'Bestätigt\':\'Bestätigung offen\'}</span>${s.logo_name?`<div><a class="logo-download" href="/api/sponsors/${Number(s.id)}/logo" download>${esc(s.logo_name)} herunterladen</a></div>`:\'\'}</section>\n        <section class="sponsor-panel sponsor-panel-wide"><div class="sponsor-panel-heading"><h3>Werbeleistungen</h3>${lines.length?benefitProgress(s):\'\'}</div>${advertising}</section>\n        ${notes}\n      </div>\n      <div class="sponsor-detail-actions"><button type="button" class="secondary" onclick="editSponsor(${Number(s.id)})">Bearbeiten</button><button type="button" class="secondary" onclick="openExtraMail(${Number(s.id)},\'request\')">Sponsoringanfrage senden</button></div>\n    </div>\n  </details>`;\n}\nfunction renderSponsors(){\n  const q=$(\'#searchInput\').value.trim().toLowerCase();\n  const f=$(\'#statusFilter\').value;\n  const list=$(\'#sponsorsBody\');\n  const opened=sponsorListYear===state.year?list.querySelector(\'details[open]\')?.dataset.sponsorId:null;\n  sponsorListYear=state.year;\n  const pf=$(\'#planSponsorFilter\').value;const rows=state.sponsors.filter(s=>!pf||pf===\'priority\'&&s.early_invoice||pf===\'excluded\'&&s.plan_excluded||pf===\'logo\'&&isConfirmed(s)&&!s.logo_confirmed).filter(s=>!q||[s.company,s.contact,s.email,s.phone].some(x=>String(x||\'\').toLowerCase().includes(q))).filter(s=>!f||s.status===f);\n  list.innerHTML=rows.length?rows.map(s=>sponsorEntry(s,opened===String(s.id))).join(\'\'):\'<p class="muted sponsor-empty">Keine Einträge gefunden.</p>\';\n}\nfunction setView(v){closeSponsorTools();state.view=v;if(v===\'reports\')loadYearComparison();if(v===\'settings\'){loadSystem(false);loadInvoiceLayout();loadMailSettings();loadTariffSettings();loadMembers()}$$(\'.view\').forEach(x=>x.classList.add(\'hidden\'));$(`#${v}View`).classList.remove(\'hidden\');$$(\'.nav-btn\').forEach(x=>x.classList.toggle(\'active\',x.dataset.view===v));$(\'#pageTitle\').textContent={dashboard:\'Finanzübersicht\',incidents:\'Einsatzverrechnung\',reports:\'Auswertungen\',sponsors:\'Sponsoren verwalten\',donations:\'Spenden verwalten\',tasks:\'Offene Aufgaben\',settings:\'Einstellungen\',festival:\'Fest & Sponsoring\'}[v];updateEventTitle()}\nfunction fillSettings(){const s=state.settings;$(\'#setOrganization\').value=s.organization||\'\';$(\'#setEventName\').value=s.event_name||\'\';$(\'#setAddress\').value=s.address||\'\';$(\'#setEmail\').value=s.email||\'\';$(\'#setPhone\').value=s.phone||\'\';$(\'#setIban\').value=s.iban||\'\';$(\'#setBic\').value=s.bic||\'\';$(\'#setBank\').value=s.bank||\'\';$(\'#setRaikaIban\').value=s.raika_iban||\'\';$(\'#setRaikaBic\').value=s.raika_bic||\'\';$(\'#setRaikaBank\').value=s.raika_bank||\'\';$(\'#setRaikaHolder\').value=s.raika_holder||\'\';$(\'#setPrefix\').value=s.invoice_prefix||\'\';$(\'#setDueDays\').value=s.default_due_days??14;$(\'#setTaxNote\').value=s.tax_note||\'\';$(\'#setShowInvoiceNumber\').checked=!!s.show_invoice_number}\nfunction openSponsor(s=null){if(state.yearLoading||!state.fest||sponsorSaving)return;$(\'#sponsorForm\').reset();$(\'#spId\').value=s?.id||\'\';$(\'#dialogTitle\').textContent=s?\'Sponsor bearbeiten\':\'Sponsor hinzufügen\';$(\'#spCompany\').value=s?.company||\'\';$(\'#spContact\').value=s?.contact||\'\';$(\'#spInvoiceSalutation\').value=s?.invoice_salutation||\'\';$(\'#spSalutationMode\').value=s?.salutation_mode||\'du\';$(\'#spFirstName\').value=s?.first_name||\'\';$(\'#spEarlyInvoice\').checked=!!s?.early_invoice;$(\'#spPaymentNote\').value=s?.payment_note||\'\';$(\'#spPaymentException\').checked=!!s?.payment_exception;$(\'#spLogoConfirmed\').checked=!!s?.logo_confirmed;$(\'#spPhone\').value=s?.phone||\'\';$(\'#spEmail\').value=s?.email||\'\';$(\'#spAddressAddition\').value=s?.address_addition||\'\';$(\'#spAddress\').value=s?.address||\'\';const pack=s?.package??\'\';$(\'#spPackage\').value=pack;$(\'#spAmount\').value=s?.amount??state.packages[pack]??0;$(\'#spStatus\').value=s?.status||\'Noch nicht angefragt\';$(\'#spFollowUp\').checked=!!s?.follow_up_needed;sponsorStatusManual=false;sponsorPackageConfirmed=false;syncConfirmPackage();$(\'#spReceived\').value=s?.received_amount??0;$(\'#spPaid\').checked=!!s?.paid;$(\'#paidLabel\').textContent=$(\'#spPaid\').checked?\'Vollständig bezahlt\':Number($(\'#spReceived\').value)>0?\'Teilzahlung\':\'Offen\';$(\'#spPaymentDate\').value=s?.payment_date||\'\';$(\'#spDueDate\').value=s?(s.due_date||\'\'):(state.fest?.payment_due||\'\');$(\'#spNotes\').value=s?.notes||\'\';initSponsorLogo(s);sponsorCurrentPackage=pack;initSponsorBenefits(s?benefitLines(s.benefits):benefitLines(state.benefits[pack]),s?.completed_benefits||[]);$(\'#deleteSponsor\').classList.toggle(\'hidden\',!s);$(\'#documentActions\').classList.toggle(\'hidden\',!s);$(\'#printInvoice\').textContent=s?.invoice_number?\'Rechnung ansehen\':\'Rechnung erstellen\';initSpecialSponsor(s);$(\'#sponsorDialog\').showModal()}\nwindow.editSponsor=id=>openSponsor(state.sponsors.find(x=>x.id===id));\nfunction formSponsor(){return {natural:$(\'#spNatural\').checked,natural_value:Number($(\'#spNaturalValue\').value||0),natural_description:$(\'#spNaturalDescription\').value,main_sponsor:$(\'#spMain\').checked,payment_method:$(\'#spPaymentMethod\').value,year:state.year,company:$(\'#spCompany\').value,contact:$(\'#spContact\').value,invoice_salutation:$(\'#spInvoiceSalutation\').value,salutation_mode:$(\'#spSalutationMode\').value,first_name:$(\'#spFirstName\').value,early_invoice:$(\'#spEarlyInvoice\').checked,payment_note:$(\'#spPaymentNote\').value,payment_exception:$(\'#spPaymentException\').checked,logo_confirmed:$(\'#spLogoConfirmed\').checked,phone:$(\'#spPhone\').value,email:$(\'#spEmail\').value,address:$(\'#spAddress\').value,address_addition:$(\'#spAddressAddition\').value,package:$(\'#spPackage\').value,amount:Number($(\'#spAmount\').value||0),status:$(\'#spStatus\').value,status_manual:sponsorStatusManual,package_confirmed:sponsorPackageConfirmed,follow_up_needed:$(\'#spFollowUp\').checked,paid:$(\'#spPaid\').checked,received_amount:$(\'#spReceived\').value,completed_benefits:checkedBenefits(),payment_date:$(\'#spPaymentDate\').value,due_date:$(\'#spDueDate\').value,benefits:$(\'#spBenefits\').value,notes:$(\'#spNotes\').value,logo_received:$(\'#spLogoReceived\').checked,remove_logo:sponsorLogoRemove}}\nasync function saveSponsor(ev){\n  ev.preventDefault();if(sponsorSaving)return;\n  const id=$(\'#spId\').value,payload=formSponsor(),file=$(\'#spLogoFile\').files?.[0];\n  let body=JSON.stringify(payload),headers={};\n  if(file){\n    if(file.size>LOGO_MAX_BYTES){toast(\'Logodatei maximal 10 MB.\');return}\n    body=new FormData();body.append(\'payload\',JSON.stringify(payload));body.append(\'logo\',file);headers[\'X-FFNDF-Upload\']=\'1\';\n  }\n  $(\'#spSaveError\').classList.add(\'hidden\');sponsorSaving=true;\n  const form=$(\'#sponsorForm\');form.inert=true;\n  try{\n    await api(id?`/api/sponsors/${id}`:\'/api/sponsors\',{method:id?\'PUT\':\'POST\',body,headers});\n    $(\'#sponsorDialog\').close();await refresh();toast(\'Sponsor gespeichert\');\n  }catch(e){$(\'#spSaveError\').textContent=e.message;$(\'#spSaveError\').classList.remove(\'hidden\');$(\'#spSaveError\').scrollIntoView({block:\'nearest\'})}\n  finally{sponsorSaving=false;form.inert=false}\n}\nfunction syncSavedSponsorWorkflow(id){\n  const current=state.sponsors.find(x=>x.id===Number(id));\n  if(!current||$(\'#spId\').value!==String(id))return;\n  $(\'#printInvoice\').textContent=current.invoice_number?\'Rechnung ansehen\':\'Rechnung erstellen\';\n  if(!sponsorStatusManual&&!sponsorPackageConfirmed){$(\'#spStatus\').value=current.status;syncConfirmPackage()}\n}\nasync function ensureInvoice(s){if(s.invoice_number)return s;const d=await api(`/api/sponsors/${s.id}/invoice-number`,{method:\'POST\',body:\'{}\'});await refresh();syncSavedSponsorWorkflow(s.id);return state.sponsors.find(x=>x.id===s.id)||{...s,...d}}\nfunction printDoc(s,isReceipt=false){const st=state.settings;if(!st.address||!st.iban){toast(\'Bitte zuerst Adresse und IBAN in den Einstellungen ergänzen.\');return}const w=window.open(\'\',\'_blank\');if(!w){toast(\'Pop-up wurde blockiert.\');return}const dateText=(isReceipt?s.payment_date:s.invoice_date)||new Date().toISOString().slice(0,10);const heading=isReceipt?\'Zahlungsbestätigung\':\'Rechnung\';const number=st.show_invoice_number?(isReceipt?`Bestätigung zu ${s.invoice_number||\'Sponsoring\'}`:(s.invoice_number||\'\')):\'\';const tax=st.tax_note?`<p style="margin-top:24px">${esc(st.tax_note).replace(/\\n/g,\'<br>\')}</p>`:\'\';const paidText=isReceipt?`Hiermit bestätigen wir den Zahlungseingang über <b>${euro(s.amount)}</b> für das Sponsoring-Paket <b>${esc(s.package)}</b>.`:`Bitte überweisen Sie <b>${euro(s.amount)}</b> unter Angabe der Rechnungsnummer auf das untenstehende Konto.`;const benefits=s.benefits?`<p><b>Gegenleistungen:</b><br>${esc(s.benefits).replace(/\\n/g,\'<br>\')}</p>`:\'\';w.document.write(`<!doctype html><html><head><meta charset="utf-8"><title>${heading} ${esc(number)}</title><style>body{font-family:Arial,sans-serif;color:#222;margin:52px;line-height:1.45}.head{display:flex;justify-content:space-between;border-bottom:3px solid #a71d2a;padding-bottom:20px;margin-bottom:34px}.org{font-size:22px;font-weight:700}.muted{color:#666}h1{font-size:30px;margin:30px 0 6px}table{width:100%;border-collapse:collapse;margin:25px 0}td{padding:12px;border-bottom:1px solid #ddd}td:last-child{text-align:right}.total td{font-weight:700;border-top:2px solid #222}.foot{margin-top:50px;font-size:13px;color:#555}</style></head><body><div class="head"><div><div class="org">${esc(st.organization)}</div><div class="muted">${esc(state.fest?.event_name||st.event_name)}</div></div><div style="text-align:right">${esc(st.address).replace(/\\n/g,\'<br>\')}<br>${esc(st.email)} ${esc(st.phone)}</div></div><div>${[s.company,s.contact,s.address_addition,s.address].filter(Boolean).map(x=>esc(x).replace(/\\n/g,\'<br>\')).join(\'<br>\')}</div><h1>${heading}</h1><div class="muted">${esc(number)} · Datum: ${esc(dateText)}</div><p>Vielen Dank für die Unterstützung unseres Feuerwehrfestes.</p><table><tr><td>Sponsoring-Paket ${esc(s.package)}</td><td>${euro(s.amount)}</td></tr><tr class="total"><td>Gesamt</td><td>${euro(s.amount)}</td></tr></table><p>${paidText}</p>${benefits}${!isReceipt&&s.due_date?`<p>Fällig am: <b>${esc(s.due_date)}</b></p>`:\'\'}${tax}<div class="foot"><b>${esc(st.organization)}</b><br>${esc(st.bank)} · IBAN ${esc(st.iban)}${st.bic?\' · BIC \'+esc(st.bic):\'\'}</div><script>window.onload=()=>window.print()<\\/script></body></html>`);w.document.close()}\nlet invoicePreviewToken=0,invoicePreviewRequest=0,invoicePreviewAbort=null,invoicePreviewBlob=\'\',invoicePreviewBase=\'\',invoicePreviewPage=1,invoicePreviewPages=1,invoicePreviewZoom=1;\nfunction closeInvoicePreview(){\n  const dialog=$(\'#invoicePreviewDialog\');\n  if(dialog.open)dialog.close();\n}\nfunction releaseInvoiceImage(){\n  const image=$(\'#invoicePreviewImage\');\n  image.onload=null;image.onerror=null;image.removeAttribute(\'src\');\n  if(invoicePreviewBlob){URL.revokeObjectURL(invoicePreviewBlob);invoicePreviewBlob=\'\'}\n}\nfunction fitInvoiceImage(resetScroll=false){\n  const scroll=$(\'#invoicePreviewScroll\'),image=$(\'#invoicePreviewImage\');\n  if(scroll.classList.contains(\'hidden\')||!image.naturalWidth||!image.naturalHeight||scroll.clientHeight<=16||scroll.clientWidth<=16)return;\n  // At scale 1 both dimensions fit; never begin zoomed/cropped.\n  const scale=Math.min((scroll.clientWidth-16)/image.naturalWidth,(scroll.clientHeight-16)/image.naturalHeight,1)*invoicePreviewZoom;\n  image.style.width=Math.floor(image.naturalWidth*scale)+\'px\';\n  image.style.height=Math.floor(image.naturalHeight*scale)+\'px\';\n  if(resetScroll){scroll.scrollLeft=0;scroll.scrollTop=0}\n  $(\'#invoiceZoomOut\').disabled=invoicePreviewZoom<=1;\n  $(\'#invoiceZoomIn\').disabled=invoicePreviewZoom>=3;\n}\nfunction invoiceZoom(delta){\n  invoicePreviewZoom=Math.max(1,Math.min(3,invoicePreviewZoom+delta));\n  fitInvoiceImage(invoicePreviewZoom===1);\n}\n$(\'#invoiceZoomOut\').onclick=()=>invoiceZoom(-.25);\n$(\'#invoiceZoomIn\').onclick=()=>invoiceZoom(.25);\n$(\'#invoiceZoomFit\').onclick=()=>{invoicePreviewZoom=1;fitInvoiceImage(true)};\n$(\'#invoicePrevPage\').onclick=()=>{if(invoicePreviewPage>1)loadInvoicePage(invoicePreviewPage-1,invoicePreviewToken)};\n$(\'#invoiceNextPage\').onclick=()=>{if(invoicePreviewPage<invoicePreviewPages)loadInvoicePage(invoicePreviewPage+1,invoicePreviewToken)};\nwindow.addEventListener(\'resize\',()=>{if($(\'#invoicePreviewDialog\').open)fitInvoiceImage()});\nif(typeof ResizeObserver===\'function\'){const observer=new ResizeObserver(()=>fitInvoiceImage());observer.observe($(\'#invoicePreviewScroll\'))}\n$(\'#closeInvoicePreview\').onclick=closeInvoicePreview;\n$(\'#invoicePreviewDialog\').addEventListener(\'close\',()=>{\n  invoicePreviewToken++;invoicePreviewRequest++;\n  invoicePreviewAbort?.abort();invoicePreviewAbort=null;\n  releaseInvoiceImage();\n  invoicePreviewBase=\'\';\n  $(\'#invoicePreviewScroll\').classList.add(\'hidden\');\n  $(\'#invoiceZoomToolbar\').classList.add(\'hidden\');\n  $(\'#invoicePageControls\').classList.add(\'hidden\');\n  $(\'#invoicePreviewFrame\').src=\'about:blank\';\n  $(\'#invoicePreviewFrame\').classList.add(\'hidden\');\n  $(\'#invoicePdfDownload\').removeAttribute(\'href\');\n  $(\'#invoicePdfDownload\').classList.add(\'hidden\');$(\'#invoiceMailOpen\').classList.add(\'hidden\');\n  $(\'#invoicePrintPreview\').classList.add(\'hidden\');\n});\n$(\'#invoicePrintPreview\').onclick=()=>{\n  try{$(\'#invoicePreviewFrame\').contentWindow.print()}catch(e){toast(\'Bitte PDF speichern oder die Druckansicht verwenden.\')}\n};\nfunction showInvoiceHTML(url){\n  if(url.startsWith(\'/api/incidents/\')){\n    releaseInvoiceImage();\n    $(\'#invoicePreviewScroll\').classList.add(\'hidden\');\n    $(\'#invoiceZoomToolbar\').classList.add(\'hidden\');\n    $(\'#invoicePreviewLoading\').textContent=\'Ganzseitenvorschau nicht verfügbar. Bitte PDF speichern.\';\n    $(\'#invoicePreviewLoading\').classList.remove(\'hidden\');\n    return;\n  }\n  // If Poppler is not installed or rendering fails, force responsive HTML.\n  // Never fall back to the zoomed native PDF iframe on iOS.\n  releaseInvoiceImage();\n  $(\'#invoicePreviewScroll\').classList.add(\'hidden\');\n  $(\'#invoiceZoomToolbar\').classList.add(\'hidden\');\n  $(\'#invoicePreviewLoading\').classList.add(\'hidden\');\n  const frame=$(\'#invoicePreviewFrame\');\n  frame.classList.remove(\'hidden\');frame.src=url+\'?embedded=1&html=1\';\n  if(!state.settings.invoice_pdf_available)$(\'#invoicePrintPreview\').classList.remove(\'hidden\');\n}\nasync function loadInvoicePage(page,token){\n  const dialog=$(\'#invoicePreviewDialog\'),scroll=$(\'#invoicePreviewScroll\'),loading=$(\'#invoicePreviewLoading\'),image=$(\'#invoicePreviewImage\');\n  const requestId=++invoicePreviewRequest;\n  invoicePreviewAbort?.abort();\n  const controller=new AbortController();invoicePreviewAbort=controller;\n  const active=()=>token===invoicePreviewToken&&requestId===invoicePreviewRequest&&dialog.open;\n  invoicePreviewPage=page;\n  releaseInvoiceImage();\n  scroll.classList.add(\'hidden\');\n  $(\'#invoiceZoomToolbar\').classList.add(\'hidden\');\n  loading.textContent=\'Rechnung wird geladen …\';loading.classList.remove(\'hidden\');\n  try{\n    const response=await fetch(invoicePreviewBase+\'-preview/\'+page,{credentials:\'same-origin\',cache:\'no-store\',signal:controller.signal});\n    if(!response.ok)throw new Error(\'Ganzseitenvorschau nicht verfügbar.\');\n    const count=Number(response.headers.get(\'X-FFNDF-Page-Count\'));\n    if(!Number.isInteger(count)||count<page||count<1)throw new Error(\'Ungültige Seitenzahl.\');\n    const blob=await response.blob();\n    if(!active())return;\n    if(!blob.type.startsWith(\'image/\'))throw new Error(\'Ungültige Rechnungsvorschau.\');\n    invoicePreviewPages=count;invoicePreviewZoom=1;\n    invoicePreviewBlob=URL.createObjectURL(blob);\n    image.onload=()=>{\n      if(!active())return;\n      loading.classList.add(\'hidden\');\n      $(\'#invoiceZoomToolbar\').classList.remove(\'hidden\');\n      $(\'#invoicePageControls\').classList.toggle(\'hidden\',count<=1);\n      $(\'#invoicePageLabel\').textContent=page+\' / \'+count;\n      $(\'#invoicePrevPage\').disabled=page<=1;\n      $(\'#invoiceNextPage\').disabled=page>=count;\n      scroll.classList.remove(\'hidden\');\n      fitInvoiceImage(true);\n      requestAnimationFrame(()=>{if(active())fitInvoiceImage(true)});\n    };\n    image.onerror=()=>{if(active())showInvoiceHTML(invoicePreviewBase)};\n    image.src=invoicePreviewBlob;\n  }catch(e){if(active()&&e.name!==\'AbortError\'){if(!invoicePreviewBase.startsWith(\'/api/incidents/\'))toast(\'Ganzseitenvorschau nicht verfügbar – lesbare Druckansicht wird verwendet.\');showInvoiceHTML(invoicePreviewBase)}}\n}\nasync function invoiceCurrent(){\n  let s=state.sponsors.find(x=>x.id==$(\'#spId\').value);if(!s)return;\n  if(!state.settings.address||!state.settings.iban){toast(\'Bitte zuerst Adresse und IBAN in den Einstellungen ergänzen.\');return}\n  const dialog=$(\'#invoicePreviewDialog\'),loading=$(\'#invoicePreviewLoading\');\n  if(dialog.open)return;\n  if(!s.invoice_number&&!confirm(\'Rechnung für die gespeicherten Sponsordaten erstellen?\'))return;\n  const token=++invoicePreviewToken;\n  $(\'#invoicePreviewTitle\').textContent=\'Rechnung\';\n  $(\'#invoicePreviewCompany\').textContent=s.company||\'\';\n  loading.textContent=\'Rechnung wird geladen …\';loading.classList.remove(\'hidden\');\n  $(\'#invoicePreviewFrame\').classList.add(\'hidden\');\n  $(\'#invoicePreviewScroll\').classList.add(\'hidden\');\n  $(\'#invoiceZoomToolbar\').classList.add(\'hidden\');\n  $(\'#invoicePdfDownload\').classList.add(\'hidden\');$(\'#invoiceMailOpen\').classList.add(\'hidden\');\n  $(\'#invoicePrintPreview\').classList.add(\'hidden\');\n  dialog.showModal();\n  try{\n    s=await ensureInvoice(s);\n    if(token!==invoicePreviewToken||!dialog.open)return;\n    const url=\'/api/sponsors/\'+Number(s.id)+\'/invoice\';\n    invoicePreviewBase=url;\n    if(state.settings.invoice_pdf_available){\n      $(\'#invoicePdfDownload\').href=url+\'.pdf\';\n      $(\'#invoicePdfDownload\').classList.remove(\'hidden\');$(\'#invoiceMailOpen\').classList.remove(\'hidden\');\n    }\n    if(state.settings.invoice_preview_available)await loadInvoicePage(1,token);\n    else showInvoiceHTML(url);\n  }catch(e){if(token===invoicePreviewToken&&dialog.open){loading.textContent=e.message;toast(e.message)}}\n}\nasync function receiptCurrent(){let s=state.sponsors.find(x=>x.id==$(\'#spId\').value);if(!s)return;if(!(s.received_amount>0)){toast(\'Zuerst einen Zahlungseingang speichern.\');return}try{window.open(\'/api/sponsors/\'+s.id+\'/document/receipt.pdf\',\'_blank\')}catch(e){toast(e.message)}}\n$(\'#showLogin\').onclick=()=>setAuthMode(\'login\');$(\'#showRegister\').onclick=()=>setAuthMode(\'register\');\n$(\'#loginForm\').addEventListener(\'submit\',async e=>{e.preventDefault();try{const d=await api(\'/api/login\',{method:\'POST\',body:JSON.stringify({email:$(\'#loginEmail\').value,password:$(\'#loginPassword\').value})});state.user=d.user;location.reload()}catch(err){toast(err.message)}});\n$(\'#registerForm\').addEventListener(\'submit\',async e=>{e.preventDefault();try{const d=await api(\'/api/register\',{method:\'POST\',body:JSON.stringify({display_name:$(\'#regName\').value,email:$(\'#regEmail\').value,password:$(\'#regPassword\').value,registration_code:$(\'#regCode\').value})});state.user=d.user;location.reload()}catch(err){toast(err.message)}});\n$(\'#logoutBtn\').onclick=async()=>{try{await api(\'/api/logout\',{method:\'POST\',body:\'{}\'});state.user=null;memberRows=[];$(\'#membersCard\').classList.add(\'hidden\');$(\'#memberList\').replaceChildren();$(\'#memberForm\').reset();$(\'#memberForm\').classList.add(\'hidden\');invoiceLayoutOwner=null;invoiceLayoutDraft=null;location.reload()}catch(e){toast(e.message)}};$(\'#mobileLogout\').onclick=()=>$(\'#logoutBtn\').click();\n$$(\'.nav-btn\').forEach(b=>b.addEventListener(\'click\',()=>setView(b.dataset.view)));$(\'#goSponsors\').onclick=()=>setView(\'sponsors\');$(\'#addSponsorTop\').onclick=()=>openSponsor();$(\'#closeDialog\').onclick=()=>$(\'#sponsorDialog\').close();$(\'#closeDialog2\').onclick=()=>$(\'#sponsorDialog\').close();$(\'#sponsorForm\').addEventListener(\'submit\',saveSponsor);$(\'#sponsorDialog\').addEventListener(\'cancel\',e=>{if(sponsorSaving)e.preventDefault()});\nlet sponsorStatusManual=false,sponsorPackageConfirmed=false;\nfunction syncConfirmPackage(){\n const st=$(\'#spStatus\').value;\n $(\'#confirmPackageRow\').classList.toggle(\'hidden\',!$(\'#spPackage\').value||confirmedStatuses.has(st));\n}\nfunction confirmCurrentPackage(){\n if(!$(\'#spPackage\').value)return;\n sponsorPackageConfirmed=true;sponsorStatusManual=false;\n if(!confirmedStatuses.has($(\'#spStatus\').value))$(\'#spStatus\').value=\'Zugesagt\';\n syncConfirmPackage();\n}\n$(\'#confirmPackage\').onclick=confirmCurrentPackage;\n$(\'#spStatus\').addEventListener(\'change\',()=>{sponsorStatusManual=true;sponsorPackageConfirmed=false;if($(\'#spStatus\').value===\'Bezahlt\'){ $(\'#spReceived\').value=Math.max(Number($(\'#spReceived\').value||0),cashTarget());syncSponsorPayment() }syncConfirmPackage()});\n$(\'#spPackage\').addEventListener(\'change\',()=>{\n  const p=$(\'#spPackage\').value;\n  if($(\'#spId\').value&&!confirm(\'Paket wechseln? Preis und vereinbarte Leistungen werden durch die Standardwerte dieses Pakets ersetzt.\')){$(\'#spPackage\').value=sponsorCurrentPackage;return}\n  const done=checkedBenefits();\n  sponsorCurrentPackage=p;$(\'#spAmount\').value=state.packages[p]??0;\n  setSponsorBenefitSelection(benefitLines(state.benefits[p]),done);\n  if(p)confirmCurrentPackage();else{if([\'Zugesagt\',\'Noch nicht angefragt\',\'Angefragt\'].includes($(\'#spStatus\').value))$(\'#spStatus\').value=\'Noch nicht angefragt\';sponsorPackageConfirmed=false;sponsorStatusManual=false;syncConfirmPackage()}\n  syncSponsorPayment();\n});\n$(\'#spPaid\').addEventListener(\'change\',()=>{if($(\'#spPaid\').checked)$(\'#spReceived\').value=Math.max(Number($(\'#spReceived\').value||0),cashTarget());else if(Number($(\'#spReceived\').value)>=cashTarget())$(\'#spReceived\').value=0;syncSponsorPayment()});\n$(\'#spReceived\').oninput=syncSponsorPayment;$(\'#spAmount\').oninput=syncSponsorPayment;\n$(\'#statusBars\').addEventListener(\'click\',e=>{const b=e.target.closest(\'button[data-status]\');if(!b)return;$(\'#searchInput\').value=\'\';$(\'#statusFilter\').value=b.dataset.status;setView(\'sponsors\');renderSponsors();$(\'#pageTitle\').scrollIntoView({block:\'start\'})});\n$(\'#searchInput\').addEventListener(\'input\',renderSponsors);$(\'#planSponsorFilter\').addEventListener(\'change\',renderSponsors);$(\'#statusFilter\').addEventListener(\'change\',renderSponsors);$(\'#yearSelect\').addEventListener(\'change\',()=>switchYear(Number($(\'#yearSelect\').value)));function closeSponsorTools(){ $(\'#sponsorTools\').open=false; }\ndocument.addEventListener(\'click\',e=>{const tools=$(\'#sponsorTools\');if(tools.open&&!tools.contains(e.target))closeSponsorTools()});\ndocument.addEventListener(\'keydown\',e=>{if(e.key===\'Escape\'&&$(\'#sponsorTools\').open){closeSponsorTools();$(\'#sponsorTools summary\').focus()}});\n$(\'#exportBtn\').onclick=()=>{closeSponsorTools();location.href=`/api/export.csv?year=${state.year}`};\n$(\'#deleteSponsor\').onclick=async()=>{const id=$(\'#spId\').value;if(!id||!confirm(\'Sponsor wirklich löschen?\'))return;try{await api(`/api/sponsors/${id}`,{method:\'DELETE\'});$(\'#sponsorDialog\').close();await refresh();toast(\'Sponsor gelöscht\')}catch(e){toast(e.message)}};\n$(\'#printInvoice\').onclick=invoiceCurrent;$(\'#printReceipt\').onclick=receiptCurrent;\n$(\'#rolloverBtn\').onclick=async()=>{\n  closeSponsorTools();const from=state.year;\n  const to=Number(prompt(`Sponsoren von ${from} in welches Jahr übernehmen?`,from+1));\n  if(!Number.isInteger(to)||to<2000||to>2100||to===from)return;\n  try{\n    const target=await api(\'/api/fest/\'+to);\n    if(!target.saved){\n      if(confirm(`Bitte zuerst die Fest- und Sponsoring-Einstellungen für ${to} speichern. Jetzt öffnen?`))await switchYear(to,true);\n      return;\n    }\n    if(!confirm(`Sponsoren nach ${to} übernehmen? Die Beträge und Gegenleistungen werden aus den Paket-Einstellungen des Zieljahres übernommen. Zahlungen und erledigte Leistungen werden nicht übertragen.`))return;\n    const d=await api(\'/api/rollover\',{method:\'POST\',body:JSON.stringify({from_year:from,to_year:to,use_target_packages:true})});\n    toast(`${d.count} Sponsoren nach ${to} übernommen`);await loadBase();\n  }catch(e){toast(e.message)}\n};\n$(\'#settingsForm\').addEventListener(\'submit\',async e=>{e.preventDefault();const settings={organization:$(\'#setOrganization\').value,event_name:$(\'#setEventName\').value,address:$(\'#setAddress\').value,email:$(\'#setEmail\').value,phone:$(\'#setPhone\').value,iban:$(\'#setIban\').value,bic:$(\'#setBic\').value,bank:$(\'#setBank\').value,raika_iban:$(\'#setRaikaIban\').value,raika_bic:$(\'#setRaikaBic\').value,raika_bank:$(\'#setRaikaBank\').value,raika_holder:$(\'#setRaikaHolder\').value,invoice_prefix:$(\'#setPrefix\').value,default_due_days:Number($(\'#setDueDays\').value||14),tax_note:$(\'#setTaxNote\').value,show_invoice_number:$(\'#setShowInvoiceNumber\').checked};try{await api(\'/api/settings\',{method:\'PUT\',body:JSON.stringify({settings})});state.settings={...state.settings,...settings};setView(state.view);toast(\'Einstellungen gespeichert\')}catch(e){toast(e.message)}});\n$(\'#passwordForm\').addEventListener(\'submit\',async e=>{e.preventDefault();try{await api(\'/api/change-password\',{method:\'POST\',body:JSON.stringify({current_password:$(\'#pwCurrent\').value,new_password:$(\'#pwNew\').value})});e.target.reset();toast(\'Passwort geändert\')}catch(err){toast(err.message)}});\nconst localDate=()=>new Date().toLocaleDateString(\'sv-SE\');\nconst actual=s=>Number(s.received_amount||0);\nconst missing=s=>Math.max(0,Number(s.amount||0)-Number(s.natural_value||0)-actual(s));\nconst benefitLines=txt=>[...new Set((txt||\'\').split(\'\\n\').map(x=>x.trim()).filter(Boolean))];\nfunction checkedBenefits(){return $$(\'#benefitChecks input:checked\').map(i=>i.value)}\nfunction benefitProgress(s){const lines=benefitLines(s.benefits), done=lines.filter(x=>(s.completed_benefits||[]).includes(x));return lines.length?\'<span class="badge \'+(done.length===lines.length?\'ok\':\'\')+\'">\'+done.length+\'/\'+lines.length+\' erledigt</span>\':\'—\'}\nfunction renderBenefitChecks(done=[]){const lines=benefitLines($(\'#spBenefits\').value);$(\'#benefitChecks\').innerHTML=lines.length?lines.map(x=>`<label class="check-item"><input type="checkbox" value="${esc(x)}" ${done.includes(x)?\'checked\':\'\'}><span>${esc(x)}</span></label>`).join(\'\'):\'<p class="muted hint">Keine Werbeleistungen vereinbart.</p>\'}\n// Sponsor agreements: selection and fulfilment are independent.\nlet sponsorCurrentPackage=\'Bronze\', sponsorBenefitOptions=[];\nfunction initSponsorBenefits(selected,done=[]){\n  sponsorBenefitOptions=[...new Set([...(state.catalog||[]),...selected])];\n  $(\'#extraBenefitForm\').reset();\n  $(\'#spExtraBenefit\').setCustomValidity(\'\');\n  setSponsorBenefitSelection(selected,done);\n}\nfunction setSponsorBenefitSelection(selected,done=[]){\n  sponsorBenefitOptions=[...new Set([...sponsorBenefitOptions,...selected])];\n  const defaults=benefitLines(state.benefits[sponsorCurrentPackage]);\n  $(\'#spBenefitChoices\').innerHTML=sponsorBenefitOptions.length?sponsorBenefitOptions.map(item=>\n    `<label class="check-item"><input type="checkbox" value="${esc(item)}" ${selected.includes(item)?\'checked\':\'\'}><span>${esc(item)}${defaults.includes(item)?\'<small>Im Paket enthalten</small>\':\'\'}</span></label>`\n  ).join(\'\'):\'<p class="muted hint">Noch keine Leistungen hinterlegt.</p>\';\n  $(\'#spBenefits\').value=selected.join(\'\\n\');\n  renderBenefitChecks(done);\n}\n$(\'#spBenefitChoices\').addEventListener(\'change\',()=>{\n  const done=checkedBenefits();\n  $(\'#spBenefits\').value=$$(\'#spBenefitChoices input:checked\').map(i=>i.value).join(\'\\n\');\n  renderBenefitChecks(done);\n});\nfunction openExtraBenefit(){\n  if(sponsorSaving||!$(\'#sponsorDialog\').open||$(\'#extraBenefitDialog\').open)return;\n  const input=$(\'#spExtraBenefit\');\n  $(\'#extraBenefitForm\').reset();input.setCustomValidity(\'\');\n  $(\'#extraBenefitDialog\').showModal();input.focus();\n}\nfunction closeExtraBenefit(){\n  if($(\'#extraBenefitDialog\').open)$(\'#extraBenefitDialog\').close();\n}\nfunction addIndividualBenefit(ev){\n  ev.preventDefault();\n  if(!$(\'#sponsorDialog\').open||!$(\'#extraBenefitDialog\').open||sponsorSaving)return;\n  const input=$(\'#spExtraBenefit\'),item=input.value.trim();\n  if(!item||item.length>180||/[\\r\\n]/.test(item)){\n    input.setCustomValidity(\'Bitte eine einzelne Leistung mit höchstens 180 Zeichen eingeben.\');\n    input.reportValidity();return;\n  }\n  const existing=sponsorBenefitOptions.find(x=>x.toLowerCase()===item.toLowerCase())||item;\n  const chosen=benefitLines($(\'#spBenefits\').value);\n  if(!chosen.includes(existing))chosen.push(existing);\n  setSponsorBenefitSelection(chosen,checkedBenefits());\n  closeExtraBenefit();\n}\n$(\'#spAddBenefit\').onclick=openExtraBenefit;\n$(\'#closeExtraBenefit\').onclick=closeExtraBenefit;\n$(\'#cancelExtraBenefit\').onclick=closeExtraBenefit;\n$(\'#extraBenefitForm\').addEventListener(\'submit\',addIndividualBenefit);\n$(\'#spExtraBenefit\').addEventListener(\'input\',()=>$(\'#spExtraBenefit\').setCustomValidity(\'\'));\n$(\'#sponsorDialog\').addEventListener(\'close\',closeExtraBenefit);\n\n// Year-specific festival form. Editing the catalogue never changes saved sponsors.\nconst festFields={monitor_start_date:\'festMonitorStart\',event_name:\'festName\',start_date:\'festStart\',end_date:\'festEnd\',start_time:\'festStartTime\',end_time:\'festEndTime\',venue:\'festVenue\',contact:\'festContact\',event_notes:\'festNotes\',sponsor_deadline:\'festDeadline\',payment_due:\'festPayment\',sponsoring_notes:\'festSponsorNotes\'};\nlet festDraft=null,festEditorYear=null,festDirty=false,festSaving=false,festCopyBusy=false;\nfunction festClone(value){return JSON.parse(JSON.stringify(value))}\nfunction fillFestival(){\n  if(!state.fest)return;\n  festDraft=festClone(state.fest);festEditorYear=state.year;festDirty=false;\n  $(\'#festivalYear\').textContent=\'Fest & Sponsoring \'+state.year;\n  $(\'#festivalSaved\').textContent=state.festSaved?\'Jahreseinstellungen gespeichert.\':\'Noch nicht gespeichert – Vorlage für \'+state.year+\'.\';\n  for(const [key,id] of Object.entries(festFields))$(\'#\'+id).value=festDraft[key]||\'\';\n  const years=state.years.filter(y=>y!==state.year).sort((a,b)=>b-a);\n  $(\'#festCopyYear\').innerHTML=years.length?years.map(y=>`<option value="${y}">${y}</option>`).join(\'\'):\'<option value="">Kein anderes Jahr vorhanden</option>\';\n  $(\'#festCopy\').disabled=!years.length;\n  $(\'#festNewBenefit\').value=\'\';\n  $(\'#festMainEnabled\').checked=festDraft.main_enabled!==false;$(\'#festMainSurcharge\').value=festDraft.main_surcharge??200;renderFestTemplates();renderOverview();\n}\nfunction markFestDirty(){\n  if(state.overview?.locked)return;festDirty=true;renderOverview();\n  $(\'#festivalSaved\').textContent=\'Ungespeicherte Änderungen für \'+festEditorYear+\'.\';\n}\nfunction readFestPackages(){\n  if(!festDraft)return;\n  festDraft.main_enabled=$(\'#festMainEnabled\').checked;festDraft.main_surcharge=$(\'#festMainSurcharge\').value;\n  for(const [name,pkg] of Object.entries(festDraft.packages)){\n    const card=$(\'#festPackages [data-package="\'+name+\'"]\');\n    if(!card)continue;\n    pkg.amount=card.querySelector(\'.fest-price\').value;\n    pkg.benefits=[...card.querySelectorAll(\'input[type=checkbox]:checked\')].map(i=>i.value);\n  }\n  festDraft.overview_headings=festDraft.overview_headings||{};for(const i of $$(\'.fest-overview-heading\'))festDraft.overview_headings[festDraft.catalog[Number(i.dataset.index)]]=i.value;festDraft.descriptions=festDraft.descriptions||{};for(const i of $$(\'.fest-description\'))festDraft.descriptions[festDraft.catalog[Number(i.dataset.index)]]=i.value;\n}\nfunction renderFestTemplates(){\n  $(\'#festCatalog\').innerHTML=festDraft.catalog.length?festDraft.catalog.map((item,i)=>\n    `<div class="fest-catalog-row"><span>${esc(item)}</span><button type="button" class="fest-remove" data-remove-benefit="${i}" aria-label="Leistung entfernen: ${esc(item)}">×</button></div><details class="benefit-description"><summary>Beschreibung und Beispielbild</summary><label>Überschrift in der Übersicht<input class="fest-overview-heading" data-index="${i}" maxlength="180" value="${esc(festDraft.overview_headings?.[item]||item)}"></label><label>Beschreibung<textarea class="fest-description" data-index="${i}" maxlength="3000" rows="3">${esc(festDraft.descriptions?.[item]||\'\')}</textarea></label><label>Beispielbild (JPG/PNG, maximal 300 KB)<input type="file" class="fest-illustration" data-index="${i}" accept="image/png,image/jpeg"></label>${festDraft.illustrations?.[item]?\'<img class="example-image" src="\'+esc(festDraft.illustrations[item])+\'" alt="Beispielbild"><button type="button" data-remove-image="\'+i+\'" class="secondary compact">Bild entfernen</button>\':\'\'}</details>`\n  ).join(\'\'):\'<p class="muted hint" style="padding:10px">Noch keine Leistungen angelegt.</p>\';\n  $(\'#festPackages\').innerHTML=orderedPackages(festDraft.packages).map(([name,pkg])=>\n    `<section class="festival-package" data-package="${esc(name)}">\n      <div class="package-heading"><h3>${esc(pkg.label||name)}</h3><button type="button" class="secondary compact" data-rename-package="${esc(name)}" aria-label="Paket umbenennen">✎</button></div>\n      <label class="fest-price-label">Paketpreis (€)<input type="number" step="0.01" min="0" max="99999999.99" required class="fest-price" value="${esc(pkg.amount)}"></label>\n      <div class="checklist">${festDraft.catalog.length?festDraft.catalog.map(item=>`<label class="check-item"><input type="checkbox" value="${esc(item)}" ${pkg.benefits.includes(item)?\'checked\':\'\'}><span>${esc(item)}</span></label>`).join(\'\'):\'<p class="muted hint">Zuerst Werbeleistungen anlegen.</p>\'}</div>\n    </section>`\n  ).join(\'\');applyFestLock();\n}\nfunction addFestBenefit(){\n  if(!festDraft)return;\n  const item=$(\'#festNewBenefit\').value.trim();\n  if(!item)return;\n  if(item.length>180||/[\\r\\n]/.test(item)){toast(\'Bitte eine einzelne Leistung mit höchstens 180 Zeichen eingeben.\');return}\n  if(festDraft.catalog.length>=100){toast(\'Maximal 100 Leistungen pro Jahr.\');return}\n  if(festDraft.catalog.some(x=>x.toLowerCase()===item.toLowerCase())){toast(\'Diese Leistung ist bereits vorhanden.\');return}\n  readFestPackages();festDraft.catalog.push(item);$(\'#festNewBenefit\').value=\'\';renderFestTemplates();markFestDirty();\n}\n$(\'#festAddBenefit\').onclick=addFestBenefit;\n$(\'#festNewBenefit\').addEventListener(\'keydown\',e=>{if(e.key===\'Enter\'){e.preventDefault();addFestBenefit()}});\n$(\'#festCatalog\').addEventListener(\'click\',e=>{\n  const button=e.target.closest(\'[data-remove-benefit]\');\n  if(!button||!festDraft)return;\n  const item=festDraft.catalog[Number(button.dataset.removeBenefit)];\n  if(!item||!confirm(\'Leistung aus der Jahresvorlage entfernen? Bestehende Sponsorvereinbarungen bleiben unverändert.\'))return;\n  readFestPackages();festDraft.catalog=festDraft.catalog.filter(x=>x!==item);\n  for(const pkg of Object.values(festDraft.packages))pkg.benefits=pkg.benefits.filter(x=>x!==item);\n  renderFestTemplates();markFestDirty();\n});\n$(\'#festivalForm\').addEventListener(\'change\',e=>{if(![\'festCopyYear\',\'festNewBenefit\'].includes(e.target.id))markFestDirty()});\n$(\'#festivalForm\').addEventListener(\'input\',e=>{if(![\'festCopyYear\',\'festNewBenefit\'].includes(e.target.id))markFestDirty()});\n$(\'#festCopy\').onclick=async()=>{\n  const year=Number($(\'#festCopyYear\').value);\n  if(!festDraft||festSaving||festCopyBusy||!year||year===state.year)return;\n  if(!confirm(\'Preise und Leistungsvorlagen aus \'+year+\' laden? Aktuelle Festtermine bleiben erhalten.\'))return;\n  const editorYear=festEditorYear;festCopyBusy=true;$(\'#festCopy\').disabled=true;\n  try{\n    const other=await api(\'/api/fest/\'+year);\n    if(editorYear!==festEditorYear)return;\n    festDraft.catalog=festClone(other.config.catalog);festDraft.packages=festClone(other.config.packages);festDraft.descriptions=festClone(other.config.descriptions||{});festDraft.illustrations=festClone(other.config.illustrations||{});festDraft.overview_headings=festClone(other.config.overview_headings||{});\n    renderFestTemplates();markFestDirty();\n  }catch(e){toast(e.message)}finally{festCopyBusy=false;$(\'#festCopy\').disabled=!$(\'#festCopyYear\').value}\n};\n$(\'#festivalForm\').addEventListener(\'submit\',async e=>{\n  e.preventDefault();\n  if(!festDraft||festSaving||festCopyBusy||state.yearLoading||festEditorYear!==state.year)return;\n  for(const [key,id] of Object.entries(festFields))festDraft[key]=$(\'#\'+id).value;\n  readFestPackages();const year=festEditorYear;festSaving=true;$(\'#saveFestival\').disabled=true;\n  const form=$(\'#festivalForm\');form.classList.add(\'festival-saving\');form.inert=true;\n  try{\n    const result=await api(\'/api/fest/\'+year,{method:\'PUT\',body:JSON.stringify({config:festDraft})});\n    if(year!==state.year)return;\n    applyFest(result);\n    if(!state.years.includes(year))state.years.push(year);\n    fillFestival();renderSponsors();toast(\'Jahreseinstellungen gespeichert\');\n  }catch(err){toast(err.message)}finally{festSaving=false;$(\'#saveFestival\').disabled=!!state.overview?.locked;form.classList.remove(\'festival-saving\');form.inert=false}\n});\n\nfunction syncSponsorPayment(){const amount=Number($(\'#spAmount\').value),received=Number($(\'#spReceived\').value);$(\'#spPaid\').checked=amount>0 && received>=cashTarget();$(\'#paidLabel\').textContent=$(\'#spPaid\').checked?\'Vollständig bezahlt\':received>0?\'Teilzahlung\':\'Offen\';if(received>0&&!$(\'#spPaymentDate\').value)$(\'#spPaymentDate\').value=localDate();if(received<=0)$(\'#spPaymentDate\').value=\'\'}\nfunction isOpen(d){return !d.cancelled && (d.kind===\'Geldspende\'?missing(d)>0:!d.received)}\nfunction isReceived(d){return !d.cancelled && (d.kind===\'Geldspende\'?actual(d)>0:d.received)}\nfunction donationStatus(d){if(d.cancelled)return [\'Storniert\',\'\'];if(d.kind===\'Sachspende\')return d.received?[\'Erhalten\',\'ok\']:[\'Zugesagt\',\'warn\'];return !isOpen(d)&&actual(d)>0?[\'Erhalten\',\'ok\']:actual(d)>0?[\'Teilzahlung\',\'warn\']:[\'Zugesagt\',\'warn\']}\nfunction donationTotals(){const active=state.donations.filter(d=>!d.cancelled);const cash=active.filter(d=>d.kind===\'Geldspende\');const items=active.filter(d=>d.kind===\'Sachspende\'&&d.received);return {received:cash.reduce((a,d)=>a+actual(d),0),open:cash.reduce((a,d)=>a+missing(d),0),count:cash.filter(isReceived).length,itemCount:items.length,itemValue:items.reduce((a,d)=>a+Number(d.amount),0)}}\nfunction renderFinance(d){const t=donationTotals();const benefits=state.sponsors.filter(isConfirmed).reduce((n,s)=>n+benefitLines(s.benefits).filter(x=>!(s.completed_benefits||[]).includes(x)).length,0);\n  $(\'#statTotal\').textContent=euro(d.paid+t.received+incidentTotals().received);$(\'#naturalSummary\').textContent=state.sponsors.filter(s=>s.natural&&isConfirmed(s)).length+\' Naturalvergütungen · \'+euro(state.sponsors.filter(s=>s.natural&&isConfirmed(s)).reduce((n,s)=>n+Number(s.natural_value||0),0));$(\'#heroSponsoring\').textContent=euro(d.paid);$(\'#heroDonations\').textContent=euro(t.received);$(\'#heroOpen\').textContent=euro(d.open+t.open+incidentTotals().open);$(\'#statDonations\').textContent=euro(t.received);$(\'#statDonors\').textContent=t.count+\' erhaltene Geldspenden\';$(\'#statDonationOpen\').textContent=euro(t.open);$(\'#statInKind\').textContent=t.itemCount;$(\'#statInKindValue\').textContent=\'geschätzt \'+euro(t.itemValue)+\' · kein Geldeingang\';$(\'#statBenefits\').textContent=benefits;\n}\nfunction renderDonations(){const q=$(\'#donSearch\').value.toLowerCase().trim(),f=$(\'#donFilter\').value;\n const rows=state.donations.filter(d=>!q||[d.donor,d.contact,d.purpose,d.description].some(x=>String(x||\'\').toLowerCase().includes(q))).filter(d=>!f||f===d.kind||f===\'open\'&&isOpen(d)||f===\'thanks\'&&isReceived(d)&&!d.thanked||f===\'cancelled\'&&d.cancelled);\n $(\'#donationBody\').innerHTML=rows.length?rows.map(d=>{const [label,style]=donationStatus(d);return `<tr><td><b>${esc(d.donor||\'Anonym\')}</b><small>${esc(d.purpose||d.description||\'Allgemeine Unterstützung\')}</small></td><td>${esc(d.kind)}</td><td>${d.kind===\'Sachspende\'&&d.amount===0?\'—\':euro(d.amount)}</td><td><span class="badge ${style}">${label}</span><small>${d.kind===\'Geldspende\'?euro(d.received_amount):esc(d.donation_date||\'\')}</small></td><td>${d.thanked?\'Erledigt\':isReceived(d)?\'<span class="badge warn">Offen</span>\':\'—\'}</td><td><button class="secondary compact" onclick="editDonation(${d.id})">Öffnen</button></td></tr>`}).join(\'\'):\'<tr><td colspan="6" class="muted">Keine Spenden gefunden.</td></tr>\';\n}\nfunction taskRows(id,items,kind){$(\'#\'+id).innerHTML=items.length?items.map(x=>`<button class="recent-item task-row" onclick="${kind===\'sp\'?\'editSponsor\':\'editDonation\'}(${x.id})"><span><b>${esc(x.name)}</b><small>${esc(x.detail)}</small></span><span class="badge ${x.urgent?\'warn\':\'\'}">${esc(x.badge)}</span></button>`).join(\'\'):\'<p class="muted">Keine offenen Aufgaben.</p>\'}\nfunction renderTasks(){const today=localDate();\n const payments=state.sponsors.filter(s=>isConfirmed(s)&&missing(s)>0).sort((a,b)=>(a.due_date||\'9999\').localeCompare(b.due_date||\'9999\')).map(s=>({id:s.id,name:s.company,detail:s.due_date?(s.due_date<today?\'Überfällig seit \':\'Fällig am \')+sponsorDate(s.due_date):\'Kein Zahlungsziel\',badge:euro(missing(s)),urgent:s.due_date&&s.due_date<today}));\n taskRows(\'paymentTasks\',payments,\'sp\');taskRows(\'receiptTasks\',state.sponsors.filter(s=>s.payment_method===\'bar\'&&!s.receipt_done&&s.received_amount>0).map(s=>({id:s.id,name:s.company,detail:\'Zahlungsbestätigung senden\',badge:euro(s.received_amount)})),\'sp\');\n taskRows(\'benefitTasks\',state.sponsors.filter(s=>isConfirmed(s)&&!s.plan_excluded).map(s=>({id:s.id,name:s.company,left:benefitLines(s.benefits).filter(x=>!(s.completed_benefits||[]).includes(x))})).filter(s=>s.left.length).map(s=>({...s,detail:s.left.join(\' · \'),badge:s.left.length+\' offen\'})),\'sp\');\n taskRows(\'donationTasks\',state.donations.filter(isOpen).map(d=>({id:d.id,name:d.donor||\'Anonym\',detail:d.purpose||d.kind,badge:d.kind===\'Geldspende\'?euro(missing(d)):\'Übergabe offen\'})),\'don\');\n taskRows(\'thanksTasks\',state.donations.filter(d=>isReceived(d)&&!d.thanked).map(d=>({id:d.id,name:d.donor||\'Anonym\',detail:d.purpose||d.kind,badge:\'Dank offen\'})),\'don\');\n renderWorklist();\n}\n// The dialog buffers artwork changes until the sponsor form is saved.\nconst LOGO_MAX_BYTES=10*1024*1024;\nlet sponsorLogoOriginal=null,sponsorLogoRemove=false,sponsorSaving=false,sponsorLogoManual=false;\nfunction initSponsorLogo(s){\n  sponsorLogoOriginal=s?.logo_name?{id:s.id,name:s.logo_name}:null;\n  sponsorLogoRemove=false;\n  $(\'#spLogoFile\').value=\'\';\n  sponsorLogoManual=!!s?.logo_received;\n  $(\'#spLogoReceived\').checked=sponsorLogoManual;\n  updateLogoEditor();\n}\nfunction updateLogoEditor(){\n  const file=$(\'#spLogoFile\').files?.[0];\n  const stored=sponsorLogoOriginal&&!sponsorLogoRemove;\n  $(\'#spLogoStored\').classList.toggle(\'hidden\',!stored);\n  if(stored){\n    $(\'#spLogoDownload\').href=\'/api/sponsors/\'+Number(sponsorLogoOriginal.id)+\'/logo\';\n    $(\'#spLogoDownload\').textContent=sponsorLogoOriginal.name;\n  }else{\n    $(\'#spLogoDownload\').removeAttribute(\'href\');\n    $(\'#spLogoDownload\').textContent=\'\';\n  }\n  $(\'#spLogoPending\').classList.toggle(\'hidden\',!file);\n  $(\'#spLogoPendingName\').textContent=file?file.name+\' – wird beim Speichern hochgeladen\':\'\';\n  $(\'#spLogoReceived\').disabled=!!(stored||file);\n  $(\'#spLogoReceived\').checked=!!(stored||file||sponsorLogoManual);\n  $(\'#spLogoInfo\').textContent=sponsorLogoRemove&&!file?\'Gespeicherte Datei wird beim Speichern entfernt.\':\'PNG, JPG, WebP, PDF, SVG, EPS oder AI · maximal 10 MB. Speichern übernimmt die Datei.\';\n}\n$(\'#spLogoReceived\').addEventListener(\'change\',()=>{sponsorLogoManual=$(\'#spLogoReceived\').checked});\n$(\'#spLogoFile\').addEventListener(\'change\',()=>{\n  const file=$(\'#spLogoFile\').files?.[0];\n  if(file&&(file.size===0||file.size>LOGO_MAX_BYTES||!/\\.(png|jpe?g|webp|pdf|svg|eps|ai)$/i.test(file.name))){\n    $(\'#spLogoFile\').value=\'\';toast(\'Bitte ein unterstütztes Logo mit maximal 10 MB auswählen.\');\n  }\n  updateLogoEditor();\n});\n$(\'#spLogoClear\').onclick=()=>{\n  $(\'#spLogoFile\').value=\'\';\n  updateLogoEditor();\n};\n$(\'#spLogoRemove\').onclick=()=>{\n  if(!confirm(\'Logodatei beim Speichern entfernen?\'))return;\n  sponsorLogoRemove=true;sponsorLogoManual=false;\n  updateLogoEditor();\n};\n\n// Worklist: derived directly from the actual agreements, including historical extras.\n// All non-cancelled sponsors of the selected year remain visible unless a filter is used.\nlet worklistYear=null;\nconst pendingWork=new Set();\nfunction workKey(year,id){return year+\':\'+id}\nfunction worklistItems(benefit,confirmedOnly=false){\n  if(!benefit)return [];\n  return state.sponsors.filter(s=>s.status!==\'Abgesagt\'&&(!confirmedOnly||isConfirmed(s))&&benefitLines(s.benefits).includes(benefit)&&(!s.plan_excluded||(s.completed_benefits||[]).includes(benefit)))\n    .sort((a,b)=>a.company.localeCompare(b.company,\'de-AT\',{sensitivity:\'base\'}));\n}\nfunction renderWorklist(){\n  const select=$(\'#workBenefit\');\n  const sameYear=worklistYear===state.year;\n  const prior=sameYear?select.value:\'\';\n  worklistYear=state.year;\n  const benefits=[...new Set([...(state.catalog||[]),...state.sponsors.flatMap(s=>benefitLines(s.benefits))])];\n  select.innerHTML=\'<option value="">Leistung auswählen …</option>\'+benefits.map(b=>`<option value="${esc(b)}">${esc(b)}</option>`).join(\'\');\n  if(benefits.includes(prior))select.value=prior;\n  drawWorklist();\n}\nfunction drawWorklist(){\n  const benefit=$(\'#workBenefit\').value;\n  const rows=worklistItems(benefit,$(\'#workOnlyConfirmed\').checked);\n  const completed=rows.filter(s=>(s.completed_benefits||[]).includes(benefit)).length;\n  $(\'#workProgress\').classList.toggle(\'hidden\',!benefit);\n  $(\'#workCount\').textContent=completed+\' von \'+rows.length+\' erledigt\';\n  $(\'#workMissingLogos\').textContent=rows.filter(s=>!s.logo_received).length+\' ohne Logo\';\n  $(\'#workBar\').style.width=(rows.length?Math.round(completed*100/rows.length):0)+\'%\';\n  const visible=$(\'#workOnlyOpen\').checked?rows.filter(s=>!(s.completed_benefits||[]).includes(benefit)):rows;\n  $(\'#workRows\').innerHTML=visible.length?visible.map(s=>{\n    const checked=(s.completed_benefits||[]).includes(benefit);\n    const busy=pendingWork.has(workKey(state.year,s.id));\n    return `<div class="work-row ${checked?\'done\':\'\'}">\n      <label class="work-sponsor"><input type="checkbox" data-work-id="${Number(s.id)}" ${checked?\'checked\':\'\'} ${busy?\'disabled\':\'\'} aria-label="${esc(s.company)} – ${esc(benefit)} erledigt">\n        <span><b>${esc(s.company)}</b><small>${esc(s.package)} · ${esc(s.status)}</small></span></label>\n      <div class="work-row-end"><span class="logo-label ${s.logo_received?\'ok\':\'missing\'}">${s.logo_received?\'✓ Logo vorhanden\':\'Logo fehlt\'}</span>${s.logo_name?`<a class="logo-download" href="/api/sponsors/${Number(s.id)}/logo" download>Logo laden</a>`:\'\'}</div>\n    </div>`;\n  }).join(\'\'):\'<p class="muted work-empty">\'+(!benefit?\'Bitte zuerst eine Werbeleistung auswählen.\':rows.length&&$(\'#workOnlyOpen\').checked?\'Alle angezeigten Leistungen sind erledigt.\':\'Keine Sponsoren mit dieser Leistung.\')+\'</p>\';\n}\n$(\'#workBenefit\').addEventListener(\'change\',drawWorklist);\n$(\'#workOnlyConfirmed\').addEventListener(\'change\',drawWorklist);\n$(\'#workOnlyOpen\').addEventListener(\'change\',drawWorklist);\n$(\'#workRows\').addEventListener(\'change\',async e=>{\n  const input=e.target.closest(\'input[data-work-id]\');\n  if(!input||state.yearLoading)return;\n  const id=Number(input.dataset.workId),year=state.year,benefit=$(\'#workBenefit\').value,completed=input.checked;\n  const key=workKey(year,id);\n  if(pendingWork.has(key))return;\n  pendingWork.add(key);input.disabled=true;\n  try{\n    const result=await api(\'/api/sponsors/\'+id+\'/benefit-completion\',{method:\'PUT\',body:JSON.stringify({year,benefit,completed})});\n    if(state.year===year){\n      const s=state.sponsors.find(x=>x.id===id);\n      if(s){s.completed_benefits=result.completed_benefits;s.status=result.status||s.status}\n      // Status counts and open services must update together.\n      await refresh();\n    }\n  }catch(err){\n    toast(err.message);\n    // Refresh on a concurrent agreement edit, so the checklist is never stale.\n    if(state.year===year){try{await refresh()}catch{}}\n  }finally{\n    pendingWork.delete(key);\n    if(state.year===year)drawWorklist();\n  }\n});\n\nfunction updateDonationKind(){const item=$(\'#donKind\').value===\'Sachspende\';$(\'#donAmountLabel\').textContent=item?\'Geschätzter Wert (€ · optional)\':\'Zugesagter Betrag (€)\';$(\'#donReceivedField\').classList.toggle(\'hidden\',item);$(\'#donItemReceivedField\').classList.toggle(\'hidden\',!item);$(\'#donReceived\').disabled=item;$(\'#donMethodField\').classList.toggle(\'hidden\',item);$(\'#donDescription\').required=item}\nfunction openDonation(d=null){if(state.yearLoading||!state.fest)return;$(\'#donationForm\').reset();$(\'#donTitle\').textContent=d?\'Spende bearbeiten\':\'Spende erfassen\';$(\'#donId\').value=d?.id||\'\';$(\'#donDonor\').value=d?.donor||\'\';$(\'#donContact\').value=d?.contact||\'\';$(\'#donAddress\').value=d?.address||\'\';$(\'#donKind\').value=d?.kind||\'Geldspende\';$(\'#donPurpose\').value=d?.purpose||\'\';$(\'#donAmount\').value=d?.amount??0;$(\'#donReceived\').value=d?.received_amount??0;$(\'#donItemReceived\').checked=!!d?.received;$(\'#donDate\').value=d?.donation_date||\'\';$(\'#donMethod\').value=d?.method||\'\';$(\'#donDescription\').value=d?.description||\'\';$(\'#donThanked\').checked=!!d?.thanked;$(\'#donCancelled\').checked=!!d?.cancelled;$(\'#donNotes\').value=d?.notes||\'\';$(\'#donDocs\').classList.toggle(\'hidden\',!d||!isReceived(d));updateDonationKind();$(\'#donationDialog\').showModal()}\nwindow.editDonation=id=>{const d=state.donations.find(x=>x.id===id);if(d)openDonation(d)};\nasync function saveDonation(e){e.preventDefault();const id=$(\'#donId\').value, data={year:state.year,donor:$(\'#donDonor\').value.trim(),contact:$(\'#donContact\').value,address:$(\'#donAddress\').value,kind:$(\'#donKind\').value,purpose:$(\'#donPurpose\').value,amount:$(\'#donAmount\').value,received_amount:$(\'#donReceived\').value,received:$(\'#donItemReceived\').checked,donation_date:$(\'#donDate\').value,method:$(\'#donMethod\').value,description:$(\'#donDescription\').value,thanked:$(\'#donThanked\').checked,cancelled:$(\'#donCancelled\').checked,notes:$(\'#donNotes\').value};\n try{await api(id?\'/api/donations/\'+id:\'/api/donations\',{method:id?\'PUT\':\'POST\',body:JSON.stringify(data)});$(\'#donationDialog\').close();await refresh();toast(\'Spende gespeichert\')}catch(err){toast(err.message)}\n}\nfunction printDonation(d){if(!isReceived(d))return toast(\'Es wurde noch kein Eingang gespeichert.\');if(!d.donation_date)return toast(\'Bitte zuerst das Datum des Eingangs speichern.\');window.open(\'/api/donations/\'+d.id+\'/receipt.pdf\',\'_blank\',\'noopener\')}\n$(\'#donSearch\').oninput=renderDonations;$(\'#donFilter\').onchange=renderDonations;$(\'#donKind\').onchange=updateDonationKind;$(\'#addDonation\').onclick=()=>openDonation();$(\'#addDonationTop\').onclick=()=>openDonation();$(\'#closeDon\').onclick=$(\'#donCancel\').onclick=()=>$(\'#donationDialog\').close();$(\'#donationForm\').onsubmit=saveDonation;$(\'#donExport\').onclick=()=>location.href=\'/api/donations.csv?year=\'+state.year;$(\'#donReceipt\').onclick=()=>{const d=state.donations.find(x=>x.id===$(\'#donId\').value*1);if(d)printDonation(d)};\n$(\'#newYear\').onclick=()=>{const n=Number(prompt(\'Jahr auswählen\',state.year+1));if(!Number.isInteger(n)||n<2000||n>2100)return;switchYear(n,true)};\n\n$(\'#printAnnual\').onclick=()=>{const d=state.dashboard;if(!d)return;const t=donationTotals();const w=window.open(\'\',\'_blank\');if(!w)return toast(\'Pop-up wurde blockiert.\');const rows=[[\'Sponsoring zugesagt\',euro(d.pledged)],[\'Sponsoring eingegangen\',euro(d.paid)],[\'Sponsoring offen\',euro(d.open)],[\'Geldspenden eingegangen\',euro(t.received)],[\'Geldspenden offen\',euro(t.open)],[\'Gesamter Geldeingang\',euro(d.paid+t.received+incidentTotals().received)],[\'Sachspenden erhalten\',String(t.itemCount)],[\'Geschätzter Sachspendenwert (kein Geldeingang)\',euro(t.itemValue)]];w.document.write(\'<!doctype html><html lang="de"><head><meta charset="utf-8"><title>Jahresübersicht \'+state.year+\'</title><style>body{font:16px/1.5 Arial,sans-serif;margin:50px;color:#242830}h1{border-bottom:3px solid #a71d2a;padding-bottom:18px}table{width:100%;border-collapse:collapse}td{padding:10px;border-bottom:1px solid #ddd}td:last-child{text-align:right;font-weight:bold}</style></head><body><p>\'+esc(state.settings.organization)+\'</p><h1>Jahresübersicht \'+state.year+\'</h1><p>Zuordnung nach Bezugsjahr der Einträge; Sachspenden getrennt von Geld.</p><table>\'+rows.map(r=>\'<tr><td>\'+esc(r[0])+\'</td><td>\'+esc(r[1])+\'</td></tr>\').join(\'\')+\'</table><p>Interne Auswertung – keine Buchhaltung.</p><script>window.onload=()=>window.print()<\\/script></body></html>\');w.document.close()};\n\nconst updateCommand=\'repo="$HOME/ffndf-main-repo"; if [ -d "$repo/.git" ]; then git -C "$repo" pull --ff-only origin main; else git clone --single-branch --branch main https://github.com/kaindlniklas-design/ffndf.git "$repo"; fi && bash "$repo/install.sh"\';\nlet updateBusy=false,updateTarget=\'\',updatePoll=null,updatePolling=false,updatePollStarted=0;\nconst updatePhases=[\'queued\',\'preparing\',\'applying\',\'restarting\'];\nasync function loadSystem(check=false){\n if(updateBusy)return;\n updateBusy=true;$(\'#checkUpdate\').disabled=true;\n $(\'#updateStatus\').textContent=check?\'Suche auf GitHub …\':\'Versionsstand wird geladen …\';\n $(\'#updateAdmin\').classList.toggle(\'hidden\',state.user?.role!==\'admin\');\n $(\'#installCommand\').value=updateCommand;\n try{\n   const data=await api(\'/api/system\'+(check?\'?check=1&_=\'+Date.now():\'\'),{cache:\'no-store\'});\n   $(\'#installedVersion\').textContent=data.installed;\n   $(\'#remoteVersion\').textContent=data.latest||\'—\';\n   $(\'#updateStatus\').textContent=data.check_error||(data.update_available===true?\'Eine neue Version ist verfügbar.\':data.update_available===false?\'Deine Version ist aktuell.\':\'Tippe auf „Updates suchen“, um GitHub zu prüfen.\');\n   $(\'#manualUpdate\').open=!data.update_install_enabled;\n   const job=data.update_job||{};\n   $(\'#updateJob\').textContent=job.message||\'\';\n   const active=updatePhases.includes(job.phase);\n   $(\'#installUpdate\').classList.toggle(\'hidden\',!(state.user?.role===\'admin\'&&data.update_install_enabled&&data.update_available&&!active));\n   if(data.update_available&&!active)updateTarget=data.latest;\n   if(active&&!updatePolling){updateTarget=job.version;startUpdatePoll()}\n   $(\'#updateHistory\').innerHTML=(data.history||[]).map(h=>`<details class="update-history-entry" name="release-history"><summary><span class="release-heading"><b>Version ${esc(h.version)}</b><small>${esc(h.date)}</small></span>${h.version===data.installed?\'<span class="badge ok">Installiert</span>\':\'\'}<span class="history-chevron" aria-hidden="true"></span></summary><ul>${h.changes.map(c=>\'<li>\'+esc(c)+\'</li>\').join(\'\')}</ul></details>`).join(\'\') || \'<p class="muted">Noch keine Versionshistorie verfügbar.</p>\';\n }catch(e){$(\'#updateStatus\').textContent=e.message}\n finally{updateBusy=false;$(\'#checkUpdate\').disabled=false}\n}\n$(\'#updateHistory\').addEventListener(\'toggle\',e=>{const opened=e.target;if(opened.tagName===\'DETAILS\'&&opened.open){for(const other of $(\'#updateHistory\').querySelectorAll(\'details[open]\'))if(other!==opened)other.open=false}},true);\n$(\'#checkUpdate\').onclick=()=>loadSystem(true);\nfunction startUpdatePoll(){\n if(updatePolling)return;updatePolling=true;updatePollStarted=Date.now();\n $(\'#installUpdate\').classList.add(\'hidden\');\n const poll=async()=>{\n  if(!updatePolling)return;\n  try{\n   const d=await api(\'/api/system\'),job=d.update_job||{};\n   $(\'#updateJob\').textContent=job.message||\'Update wird vorbereitet …\';\n   if(d.installed===updateTarget&&job.phase===\'success\'){updatePolling=false;location.reload();return}\n   if([\'error\',\'rolled_back\'].includes(job.phase)){updatePolling=false;await loadSystem(true);return}\n  }catch(e){$(\'#updateJob\').textContent=\'Verbindung wird wiederhergestellt …\'}\n  if(Date.now()-updatePollStarted>600000){updatePolling=false;$(\'#updateJob\').textContent=\'Das Update benötigt länger. Bitte später erneut prüfen.\';return}\n  updatePoll=setTimeout(poll,2500);\n };\n poll();\n}\n$(\'#installUpdate\').onclick=async()=>{\n if(!updateTarget||updatePolling||!confirm(\'Version \'+updateTarget+\' installieren? FFNDf wird kurz neu gestartet.\'))return;\n $(\'#installUpdate\').disabled=true;\n try{await api(\'/api/system/install\',{method:\'POST\',body:JSON.stringify({version:updateTarget})});startUpdatePoll()}\n catch(e){$(\'#updateJob\').textContent=e.message}\n finally{$(\'#installUpdate\').disabled=false}\n};\n$(\'#copyUpdate\').onclick=async()=>{try{await navigator.clipboard.writeText(updateCommand);toast(\'Installationsbefehl kopiert. In Termius einfügen.\')}catch{const e=$(\'#installCommand\');e.focus();e.select();toast(\'Befehl markieren und kopieren.\')}};\n\n// Private invoice settings; a template import is a draft until the admin presses Save.\nconst invoiceLayoutFields={commander_title:\'invTitle\',commander_name:\'invCommander\',commander_phone:\'invCommanderPhone\',commander_email:\'invCommanderEmail\',editor_name:\'invEditor\',place:\'invPlace\',website:\'invWebsite\',account_holder:\'invHolder\',payment_reference:\'invReference\'};\nconst invoiceOrgFields={organization:\'invOrg\',address:\'invAddress\',email:\'invEmail\',phone:\'invPhone\',iban:\'invIban\',bic:\'invBic\'};\nconst INV_IMAGE_LIMIT=300*1024;\nlet invoiceLayoutDraft=null,invoiceLayoutOwner=null,invoiceLayoutBusy=false,invoiceDraftDirty=false;\nfunction validInvoiceImage(value){\n  return typeof value===\'string\'&&(!value||/^data:image\\/(jpeg|png);base64,[A-Za-z0-9+/=]+$/.test(value)&&value.length<Math.ceil(INV_IMAGE_LIMIT/3)*4+40);\n}\nfunction refreshInvoiceImages(){\n  for(const [key,id] of [[\'logo\',\'invLogoPreview\'],[\'signature\',\'invSignaturePreview\']]){\n    const img=$(\'#\'+id),value=invoiceLayoutDraft?.layout?.[key]||\'\';\n    const visible=!!value&&validInvoiceImage(value);\n    img.classList.toggle(\'hidden\',!visible);\n    if(visible)img.src=value;else img.removeAttribute(\'src\');\n  }\n  const pdfActive=!!invoiceLayoutDraft?.layout?.background_pdf;\n  $(\'#invoicePdfInfo\').classList.toggle(\'hidden\',!pdfActive);\n  for(const id of [\'invTitle\',\'invCommander\',\'invCommanderPhone\',\'invCommanderEmail\',\'invEditor\',\'invWebsite\',\'invLogoFile\',\'invLogoRemove\',\'invSignatureFile\',\'invSignatureRemove\'])$(\'#\'+id).disabled=pdfActive;\n  $(\'#invUseSignature\').disabled=pdfActive||!invoiceLayoutDraft?.layout?.signature;\n  if(pdfActive)$(\'#invUseSignature\').checked=!!invoiceLayoutDraft?.layout?.use_signature;\n  else if($(\'#invUseSignature\').disabled)$(\'#invUseSignature\').checked=false;\n}\nfunction fillInvoiceLayout(d){\n  invoiceLayoutDraft=d;\n  for(const [key,id] of Object.entries(invoiceLayoutFields))$(\'#\'+id).value=d.layout[key]||\'\';\n  for(const [key,id] of Object.entries(invoiceOrgFields))$(\'#\'+id).value=d.organization[key]||\'\';\n  $(\'#invUseSignature\').checked=!!d.layout.use_signature;\n  refreshInvoiceImages();\n}\nasync function loadInvoiceLayout(){\n  const allowed=state.user?.role===\'admin\';\n  $(\'#invoiceLayoutCard\').classList.toggle(\'hidden\',!allowed);\n  if(!allowed||invoiceLayoutBusy)return;\n  if(invoiceLayoutOwner===state.user.id&&invoiceLayoutDraft&&invoiceDraftDirty)return;\n  invoiceLayoutBusy=true;\n  const owner=state.user.id;\n  $(\'#invoiceLayoutForm\').inert=true;\n  try{\n    const d=await api(\'/api/invoice-layout\');\n    if(state.user?.id!==owner)return;\n    invoiceLayoutOwner=owner;fillInvoiceLayout(d);invoiceDraftDirty=false;\n  }catch(e){toast(e.message)}\n  finally{invoiceLayoutBusy=false;$(\'#invoiceLayoutForm\').inert=false}\n}\nfunction normalizeImportedInvoice(raw){\n  if(raw?.format!==\'FFNDF_INVOICE_LAYOUT_V1\'||!raw.layout||!raw.organization)throw new Error(\'Das ist keine FFNDf-Rechnungsvorlage.\');\n  const d={layout:{},organization:{}};\n  for(const key of Object.keys(invoiceLayoutFields)){if(typeof raw.layout[key]!==\'string\'||raw.layout[key].length>500)throw new Error(\'Ungültige Rechnungsvorlage.\');d.layout[key]=raw.layout[key]}\n  for(const key of Object.keys(invoiceOrgFields)){if(typeof raw.organization[key]!==\'string\'||raw.organization[key].length>1000)throw new Error(\'Ungültige Absenderangaben.\');d.organization[key]=raw.organization[key]}\n  for(const key of [\'logo\',\'signature\']){const value=raw.layout[key]||\'\';if(!validInvoiceImage(value))throw new Error(\'Ungültige Logodatei oder Unterschrift.\');d.layout[key]=value}\n  d.layout.use_signature=raw.layout.use_signature===true&&!!d.layout.signature;\n  d.layout.background_pdf=\'\';\n  return d;\n}\n$(\'#invoiceImport\').addEventListener(\'change\',async e=>{\n  const file=e.target.files?.[0];if(!file)return;\n  try{\n    if(file.size>1024*1024)throw new Error(\'Die Vorlagendatei ist zu groß.\');\n    let d;\n    if(/\\.pdf$/i.test(file.name)||file.type===\'application/pdf\'){\n      const value=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onerror=()=>reject(new Error(\'PDF konnte nicht gelesen werden.\'));reader.onload=()=>resolve(String(reader.result||\'\').replace(/^data:[^;]*;base64,/,\'data:application/pdf;base64,\'));reader.readAsDataURL(file)});\n      d=await api(\'/api/invoice-layout/preview-pdf\',{method:\'POST\',body:JSON.stringify({background_pdf:value})});\n    }else{\n      d=normalizeImportedInvoice(JSON.parse(await file.text()));\n    }\n    fillInvoiceLayout(d);invoiceDraftDirty=true;toast(\'Vorlage geladen. Bitte Bankdaten prüfen und speichern.\');\n  }catch(err){toast(err.message)}\n  finally{e.target.value=\'\'}\n});\n$(\'#invPdfRemove\').onclick=()=>{if(invoiceLayoutDraft&&confirm(\'PDF-Briefvorlage entfernen und zum flexiblen Layout zurückkehren?\')){invoiceLayoutDraft.layout.background_pdf=\'\';invoiceDraftDirty=true;refreshInvoiceImages()}};\nfunction imageFileData(file){\n  return new Promise((resolve,reject)=>{\n    if(!file||file.size>INV_IMAGE_LIMIT||file.size===0||!(/\\.(jpe?g|png)$/i.test(file.name))){reject(new Error(\'Bitte eine JPG- oder PNG-Datei mit maximal 300 KB auswählen.\'));return}\n    const reader=new FileReader();\n    reader.onerror=()=>reject(new Error(\'Bild konnte nicht gelesen werden.\'));\n    reader.onload=()=>{\n      let value=String(reader.result||\'\');\n      if(/^data:application\\/octet-stream;base64,/.test(value)||/^data:;base64,/.test(value))value=value.replace(/^data:[^;]*;base64,/,/\\.png$/i.test(file.name)?\'data:image/png;base64,\':\'data:image/jpeg;base64,\');\n      if(!validInvoiceImage(value)){reject(new Error(\'Ungültiges Bild.\'));return}resolve(value);\n    };\n    reader.readAsDataURL(file);\n  });\n}\nfor(const [key,id] of [[\'logo\',\'invLogoFile\'],[\'signature\',\'invSignatureFile\']]){\n  $(\'#\'+id).addEventListener(\'change\',async e=>{\n    if(!invoiceLayoutDraft||!e.target.files?.[0])return;\n    try{invoiceLayoutDraft.layout[key]=await imageFileData(e.target.files[0]);invoiceDraftDirty=true;refreshInvoiceImages()}\n    catch(err){toast(err.message)}\n    finally{e.target.value=\'\'}\n  });\n}\n$(\'#invLogoRemove\').onclick=()=>{if(invoiceLayoutDraft){invoiceLayoutDraft.layout.logo=\'\';invoiceDraftDirty=true;refreshInvoiceImages()}};\n$(\'#invSignatureRemove\').onclick=()=>{if(invoiceLayoutDraft&&confirm(\'Unterschriftsgrafik aus der Vorlage entfernen?\')){invoiceLayoutDraft.layout.signature=\'\';invoiceLayoutDraft.layout.use_signature=false;invoiceDraftDirty=true;refreshInvoiceImages()}};\n$(\'#invoiceLayoutForm\').addEventListener(\'input\',()=>{invoiceDraftDirty=true});\n$(\'#invoiceLayoutForm\').addEventListener(\'submit\',async e=>{\n  e.preventDefault();\n  if(invoiceLayoutBusy||!invoiceLayoutDraft)return;\n  const draft=invoiceLayoutDraft;\n  for(const [key,id] of Object.entries(invoiceLayoutFields))draft.layout[key]=$(\'#\'+id).value;\n  for(const [key,id] of Object.entries(invoiceOrgFields))draft.organization[key]=$(\'#\'+id).value;\n  draft.layout.use_signature=!!draft.layout.signature&&$(\'#invUseSignature\').checked;\n  invoiceLayoutBusy=true;$(\'#invSave\').disabled=true;$(\'#invoiceLayoutForm\').inert=true;\n  try{\n    const d=await api(\'/api/invoice-layout\',{method:\'PUT\',body:JSON.stringify(draft)});\n    fillInvoiceLayout(d);invoiceDraftDirty=false;Object.assign(state.settings,d.organization);fillSettings();toast(\'Rechnungsvorlage gespeichert\');\n  }catch(err){toast(err.message)}\n  finally{invoiceLayoutBusy=false;$(\'#invSave\').disabled=false;$(\'#invoiceLayoutForm\').inert=false}\n});\n\n\nlet mailSending=false,mailDraftLoading=false,mailInvoiceBase=\'\';\nconst mailFields={host:\'smtpHost\',port:\'smtpPort\',security:\'smtpSecurity\',username:\'smtpUsername\',sender:\'smtpSender\',sender_name:\'smtpSenderName\',signature:\'smtpSignature\'};\nasync function loadMailSettings(){\n const allowed=state.user?.role===\'admin\';$(\'#mailSettingsCard\').classList.toggle(\'hidden\',!allowed);if(!allowed)return;\n try{const d=await api(\'/api/mail/settings\');for(const [key,id] of Object.entries(mailFields))$(\'#\'+id).value=d.settings[key]??\'\';$(\'#smtpPassword\').value=\'\';$(\'#smtpClear\').checked=false;$(\'#smtpStatus\').textContent=d.configured?\'SMTP-Daten hinterlegt.\':\'E-Mail-Versand noch nicht eingerichtet.\'}\n catch(e){$(\'#smtpStatus\').textContent=e.message}\n}\n$(\'#mailSettingsForm\').addEventListener(\'submit\',async e=>{\n e.preventDefault();const btn=$(\'#smtpSave\');if(btn.disabled)return;btn.disabled=true;\n try{const d={};for(const [key,id] of Object.entries(mailFields))d[key]=$(\'#\'+id).value;d.password=$(\'#smtpPassword\').value;d.clear_password=$(\'#smtpClear\').checked;await api(\'/api/mail/settings\',{method:\'PUT\',body:JSON.stringify(d)});await loadMailSettings();toast(\'E-Mail-Einstellungen gespeichert.\')}\n catch(err){$(\'#smtpStatus\').textContent=err.message}finally{btn.disabled=false}\n});\n$(\'#invoiceMailOpen\').onclick=async()=>{\n if(mailDraftLoading||!invoicePreviewBase)return;\n mailDraftLoading=true;$(\'#invoiceMailOpen\').disabled=true;\n try{\n  const base=invoicePreviewBase;\n  const {draft}=await api(base+\'-mail\');\n  if(!$(\'#invoicePreviewDialog\').open||invoicePreviewBase!==base)return;\n  mailInvoiceBase=base;mailRevision=null;$(\'#documentMailTitle\').textContent=\'Rechnung per E-Mail\';$(\'#mailSend\').textContent=\'Rechnung senden\';$(\'#mailTo\').value=draft.recipient;$(\'#mailSubject\').value=draft.subject;$(\'#mailBody\').value=draft.body;\n  $(\'#mailAttachment\').textContent=[draft.filename,draft.logo_filename].filter(Boolean).join(\' · \');$(\'#mailFrom\').textContent=draft.sender?\'Von: \'+draft.sender:\'Absender noch nicht eingerichtet\';\n  $(\'#mailStatus\').textContent=draft.configured?\'Bitte Empfänger, Text und Rechnung vor dem Senden prüfen.\':\'Bitte zuerst unter Einstellungen → E-Mail-Versand die SMTP-Daten hinterlegen.\';\n  $(\'#mailSend\').disabled=!draft.configured;$(\'#invoiceMailDialog\').showModal();\n }catch(e){toast(e.message)}finally{mailDraftLoading=false;$(\'#invoiceMailOpen\').disabled=false}\n};\nfunction closeInvoiceMail(){if(!mailSending)$(\'#invoiceMailDialog\').close()}\n$(\'#mailClose\').onclick=closeInvoiceMail;$(\'#mailCancel\').onclick=closeInvoiceMail;\n$(\'#invoiceMailDialog\').addEventListener(\'cancel\',e=>{if(mailSending)e.preventDefault()});\n$(\'#invoiceMailForm\').addEventListener(\'submit\',async e=>{\n e.preventDefault();if(mailSending||$(\'#mailSend\').disabled||!mailInvoiceBase)return;\n const recipient=$(\'#mailTo\').value.trim();if(!confirm(\'Dokument jetzt an \'+recipient+\' senden?\'))return;\n mailSending=true;$(\'#mailSend\').disabled=true;$(\'#mailStatus\').textContent=\'E-Mail wird versendet …\';\n try{const result=await api(mailInvoiceBase+\'-mail\',{method:\'POST\',body:JSON.stringify({recipient,subject:$(\'#mailSubject\').value,body:$(\'#mailBody\').value,revision:mailRevision})});$(\'#mailStatus\').textContent=result.warning||\'E-Mail wurde vom Mailserver angenommen.\';try{await refresh();const id=Number(mailInvoiceBase.split(\'/\')[3]);if(mailInvoiceBase.startsWith(\'/api/sponsors/\'))syncSavedSponsorWorkflow(id)}catch{$(\'#mailStatus\').textContent+=(result.warning?\' \':\' Statusanzeige bitte neu laden.\')}}\n catch(err){$(\'#mailStatus\').textContent=err.message;$(\'#mailSend\').disabled=false}\n finally{mailSending=false}\n});\n\nlet mailRevision=null;\n$(\'#brandHome\').onclick=()=>setView(\'dashboard\');\n$(\'#zipInvoices\').onclick=()=>location.href=\'/api/invoices.zip?year=\'+state.year;\nfunction cashTarget(){return Math.max(0,Number($(\'#spAmount\').value||0)-($(\'#spNatural\').checked?Number($(\'#spNaturalValue\').value||0):0))}\nfunction initSpecialSponsor(s){\n  $(\'#spSaveError\').classList.add(\'hidden\');$(\'#spNatural\').checked=!!s?.natural;$(\'#spNaturalDetails\').classList.toggle(\'hidden\',!s?.natural);\n  $(\'#spNaturalDescription\').value=s?.natural_description||\'\';$(\'#spNaturalValue\').value=s?.natural?s.natural_value:state.packages.Gold||0;\n  $(\'#spMain\').checked=!!s?.main_sponsor;const other=state.sponsors.find(x=>x.main_sponsor&&x.id!==s?.id);\n  $(\'#spMain\').disabled=!!other||(!state.fest?.main_enabled&&!s?.main_sponsor);$(\'#spMainHint\').textContent=other?\' – bereits \'+other.company:\'\';\n  $(\'#spPackage\').disabled=!!(s?.main_sponsor||s?.natural);$(\'#spAmount\').readOnly=!!(s?.main_sponsor||s?.natural);$(\'#spPaymentMethod\').value=s?.payment_method||\'\';\n  $(\'#spRequestMail\').disabled=!state.overview?.locked;$(\'#spReceiptMail\').disabled=!(Number(s?.received_amount)>0);\n  $(\'#spReceiptDone\').classList.toggle(\'hidden\',!(s?.payment_method===\'bar\'&&!s.receipt_done));\n}\nfunction changeSpecialSponsor(){\n const enabled=$(\'#spNatural\').checked||$(\'#spMain\').checked;\n const done=checkedBenefits();let lines=benefitLines($(\'#spBenefits\').value).filter(x=>![\'Festplakat\',\'Titelseite des Festflyers\'].includes(x));\n if(enabled){$(\'#spPackage\').value=\'Gold\';sponsorCurrentPackage=\'Gold\';lines=[...new Set([...benefitLines(state.benefits.Gold),...lines])];confirmCurrentPackage();}\n $(\'#spPackage\').disabled=enabled;$(\'#spAmount\').readOnly=enabled;\n $(\'#spNaturalDetails\').classList.toggle(\'hidden\',!$(\'#spNatural\').checked);\n if($(\'#spMain\').checked)lines.push(\'Festplakat\',\'Titelseite des Festflyers\');\n const saved=state.sponsors.find(x=>x.id===Number($(\'#spId\').value));const base=saved&&(saved.main_sponsor||saved.natural)?Number(saved.amount)-Number(saved.main_surcharge||0):Number(state.packages[$(\'#spPackage\').value]||0);$(\'#spAmount\').value=base+($(\'#spMain\').checked?Number(saved?.main_sponsor?saved.main_surcharge:state.fest.main_surcharge??200):0);\n setSponsorBenefitSelection(lines,done);syncSponsorPayment()\n}\n$(\'#spNatural\').onchange=changeSpecialSponsor;$(\'#spMain\').onchange=changeSpecialSponsor;\n$(\'#spNaturalValue\').oninput=syncSponsorPayment;\n$(\'#spPaymentMethod\').onchange=()=>{if($(\'#spPaymentMethod\').value===\'bar\'){if(!confirm(\'Vollständigen offenen Geldbetrag als bar erhalten erfassen?\')){$(\'#spPaymentMethod\').value=\'\';return}$(\'#spReceived\').value=Math.max(Number($(\'#spReceived\').value||0),cashTarget());$(\'#spStatus\').value=\'Bezahlt\';sponsorStatusManual=true;syncSponsorPayment()}};\n$(\'#spRequestMail\').onclick=()=>openExtraMail(Number($(\'#spId\').value),\'request\');\n$(\'#spReceiptMail\').onclick=()=>openExtraMail(Number($(\'#spId\').value),\'receipt\');\n$(\'#spReceiptDone\').onclick=async()=>{if(!confirm(\'Zahlungsbestätigung als erledigt markieren?\'))return;try{await api(\'/api/sponsors/\'+$(\'#spId\').value+\'/receipt-done\',{method:\'POST\',body:\'{}\'});await refresh();$(\'#spReceiptDone\').classList.add(\'hidden\');toast(\'Aufgabe erledigt\')}catch(e){$(\'#spSaveError\').textContent=e.message;$(\'#spSaveError\').classList.remove(\'hidden\')}};\nwindow.openExtraMail=async(id,kind)=>{\n if(!id||mailDraftLoading||mailSending)return;\n const base=\'/api/sponsors/\'+id+\'/document/\'+kind;mailDraftLoading=true;\n try{const {draft}=await api(base+\'-mail\');mailInvoiceBase=base;mailRevision=draft.revision;$(\'#documentMailTitle\').textContent=kind===\'request\'?\'Sponsoringanfrage\':\'Zahlungsbestätigung\';$(\'#mailSend\').textContent=\'E-Mail senden\';$(\'#mailTo\').value=draft.recipient;$(\'#mailSubject\').value=draft.subject;$(\'#mailBody\').value=draft.body;$(\'#mailAttachment\').innerHTML=draft.filename?\'<a href="\'+base+\'.pdf" target="_blank" rel="noopener">\'+esc(draft.filename)+\'</a>\':\'Kein Anhang\';$(\'#mailFrom\').textContent=draft.sender?\'Von: \'+draft.sender:\'Absender noch nicht eingerichtet\';$(\'#mailStatus\').textContent=draft.configured?\'Bitte Empfänger, Text und PDF vor dem Senden prüfen.\':\'Bitte SMTP in den Einstellungen einrichten.\';$(\'#mailSend\').disabled=!draft.configured;$(\'#invoiceMailDialog\').showModal()}\n catch(e){if($(\'#sponsorDialog\').open){$(\'#spSaveError\').textContent=e.message;$(\'#spSaveError\').classList.remove(\'hidden\')}else toast(e.message)}finally{mailDraftLoading=false}\n};\nfunction applyFestLock(){\n const locked=!!state.overview?.locked;\n if(locked)$$(\'#festivalForm input,#festivalForm textarea,#festivalForm select,#festivalForm button\').forEach(x=>x.disabled=true);\n else {$$(\'#festivalForm input,#festivalForm textarea,#festivalForm select,#festivalForm button\').forEach(x=>x.disabled=false);$(\'#festCopy\').disabled=!$(\'#festCopyYear\').value}\n}\nfunction renderOverview(){\n const info=state.overview||{},rows=info.revisions||[],admin=state.user?.role===\'admin\',locked=!!info.locked;\n $(\'#overviewStatus\').textContent=locked?\'Freigegeben – Fest- und Paketdaten sind gesperrt.\':festDirty?\'Bitte Änderungen zuerst speichern.\':\'Entwurf – PDF erzeugen, prüfen und freigeben.\';\n $(\'#overviewGenerate\').classList.toggle(\'hidden\',!admin||locked);$(\'#overviewGenerate\').disabled=festDirty||!state.festSaved;\n $(\'#overviewRelease\').classList.toggle(\'hidden\',!admin||locked);$(\'#overviewRelease\').disabled=festDirty||!rows.length||!!rows[0].released;\n $(\'#overviewUpload\').classList.toggle(\'hidden\',!admin||locked);$(\'#overviewUpload\').disabled=festDirty||!state.festSaved;\n $(\'#overviewRevise\').classList.toggle(\'hidden\',!admin||!locked);\n const hist=info.historical_offer;\n const histLink=info.historical_pdf?\'<a class="archive-link" target="_blank" rel="noopener" href="/api/fest/\'+state.year+\'/historical-overview.pdf">Original-Sponsoringübersicht \'+state.year+\' (PDF)</a>\':\'<p class="muted hint">Original-PDF noch nicht im privaten Archiv.</p>\';\n $(\'#historicalOffer\').innerHTML=hist?\'<div class="historical-offer"><h3>Historisches Angebot \'+state.year+\'</h3><p class="muted">Fest: \'+esc(sponsorDate(hist.date))+\' · Monitorwerbung ab \'+esc(sponsorDate(hist.monitor_start))+\'</p>\'+hist.packages.map(p=>\'<details><summary><b>\'+esc(p.label)+\'</b> · \'+esc(euro(p.amount))+\'</summary><ul>\'+p.benefits.map(b=>\'<li>\'+esc(b)+\'</li>\').join(\'\')+\'</ul></details>\').join(\'\')+histLink+\'</div>\':info.historical_pdf?histLink:\'\';\n $(\'#overviewVersions\').innerHTML=rows.map(r=>\'<p><a target="_blank" rel="noopener" href="/api/fest/\'+state.year+\'/overview/\'+r.revision+\'.pdf">Version \'+r.revision+\' · \'+(r.released?\'freigegeben\':\'Vorschau\')+\'</a></p>\').join(\'\');\n applyFestLock()\n}\n$(\'#festPackages\').addEventListener(\'click\',e=>{let b=e.target.closest(\'[data-rename-package]\');if(!b||state.overview?.locked)return;readFestPackages();const k=b.dataset.renamePackage;const name=prompt(\'Paketname ändern\',festDraft.packages[k].label||k);if(name&&name.trim()){festDraft.packages[k].label=name.trim().slice(0,70);renderFestTemplates();markFestDirty()}});\n$(\'#festCatalog\').addEventListener(\'change\',e=>{const f=e.target;if(!f.matches(\'.fest-illustration\')||state.overview?.locked||!f.files[0])return;const file=f.files[0],key=festDraft.catalog[Number(f.dataset.index)],y=state.year;if(file.size>300*1024)return toast(\'Bild maximal 300 KB.\');const reader=new FileReader();reader.onload=()=>{if(y!==state.year||state.overview?.locked)return;readFestPackages();festDraft.illustrations=festDraft.illustrations||{};festDraft.illustrations[key]=reader.result;renderFestTemplates();markFestDirty()};reader.readAsDataURL(file)});\n$(\'#festCatalog\').addEventListener(\'click\',e=>{const b=e.target.closest(\'[data-remove-image]\');if(!b||state.overview?.locked)return;readFestPackages();delete festDraft.illustrations[festDraft.catalog[Number(b.dataset.removeImage)]];renderFestTemplates();markFestDirty()});\nasync function reloadOverview(){const result=await api(\'/api/fest/\'+state.year);applyFest(result);fillFestival();renderSponsors()}\n$(\'#overviewGenerate\').onclick=async()=>{const btn=$(\'#overviewGenerate\');btn.disabled=true;try{const d=await api(\'/api/fest/\'+state.year+\'/overview\',{method:\'POST\',body:\'{}\'});await reloadOverview();toast(\'PDF-Vorschau erzeugt. Bitte Version \'+d.revision+\' öffnen und kontrollieren.\')}catch(e){toast(e.message)}finally{renderOverview()}};\n$(\'#overviewRelease\').onclick=async()=>{if(!confirm(\'Kontrollierte PDF-Version freigeben und die Jahresdaten sperren?\'))return;try{await api(\'/api/fest/\'+state.year+\'/overview/release\',{method:\'POST\',body:JSON.stringify({revision:state.overview.revisions[0].revision})});await reloadOverview();toast(\'Sponsoringübersicht freigegeben\')}catch(e){toast(e.message)}};\n$(\'#overviewRevise\').onclick=async()=>{if(!confirm(\'Neue Revision beginnen? Versand ist bis zur nächsten Freigabe gesperrt. Alte PDFs bleiben erhalten.\'))return;try{await api(\'/api/fest/\'+state.year+\'/overview/revise\',{method:\'POST\',body:\'{}\'});await reloadOverview()}catch(e){toast(e.message)}};\nconst incFields={incident_date:\'incDate\',incident_number:\'incNumber\',location:\'incLocation\',description:\'incDescription\',recipient:\'incRecipient\',contact:\'incContact\',address:\'incAddress\',email:\'incEmail\',insurance:\'incInsurance\',reference:\'incReference\',legal_reason:\'incLegal\',chargeable:\'incChargeable\'};\nlet incTariff=null,incRows=[],tariffSettings=null,incLoading=0;\nfunction incidentById(id){return (state.incidents||[]).find(x=>x.id===Number(id))}\nfunction incidentTotals(){const a=state.incidents||[],b=a.filter(x=>x.invoice_number);return {count:a.length,issued:b.length,received:b.reduce((n,x)=>n+x.received,0),open:b.reduce((n,x)=>n+x.open,0),total:b.reduce((n,x)=>n+x.total,0)}}\nfunction incidentList(){\n const q=$(\'#incidentSearch\').value.toLowerCase(),f=$(\'#incidentFilter\').value;\n const a=(state.incidents||[]).filter(x=>!f||x.status===f).filter(x=>[x.payload.incident_number,x.payload.recipient,x.payload.location,x.payload.description].join(\' \').toLowerCase().includes(q));\n const list=$(\'#incidentList\'),opened=list.querySelector(\'details[open]\')?.dataset.incident;\n list.innerHTML=a.length?a.map(x=>{const p=x.payload,id=x.id,draft=x.status===\'Entwurf\',issued=!!x.invoice_number;\n return \'<details class="sponsor-entry" name="incidents" data-incident="\'+id+\'" \'+(String(id)===opened?\'open\':\'\')+\'><summary class="sponsor-summary"><span class="sponsor-summary-main"><b class="sponsor-name">\'+esc(p.incident_number)+\' · \'+esc(p.recipient||p.location||\'Einsatz\')+\'</b><span class="sponsor-meta">\'+esc(sponsorDate(x.incident_date))+\' · \'+esc(euro(x.total))+\' <span class="badge">\'+esc(x.status)+\'</span></span></span><span class="sponsor-chevron"></span></summary><div class="sponsor-expanded"><section class="sponsor-panel"><h3>Einsatzdaten</h3><p>\'+esc(p.description)+\'</p><dl>\'+sponsorFact(\'Ort\',p.location)+sponsorFact(\'Empfänger\',p.recipient)+sponsorFact(\'Adresse\',p.address)+sponsorFact(\'Tarif\',p.tariff_title)+sponsorFact(\'Begründung\',p.legal_reason)+sponsorFact(\'Rechnungsnummer\',x.invoice_number)+sponsorFact(\'Fälligkeit\',sponsorDate(x.due_date))+ (issued?sponsorFact(\'Erhalten\',euro(x.received))+sponsorFact(\'Offen\',euro(x.open)):\'\')+\'</dl></section><section class="sponsor-panel"><h3>Positionen</h3>\'+p.lines.map(l=>\'<div class="inc-breakdown"><b>\'+esc(l.code+\' · \'+l.name)+\'</b><small>\'+esc(l.basis)+\'</small><strong>\'+esc(euro(l.amount))+\'</strong></div>\').join(\'\')+\'</section><div class="document-actions">\'+(draft?\'<button class="secondary" onclick="openIncident(\'+id+\')">Bearbeiten</button>\'+(p.chargeable===\'yes\'?\'<button class="secondary" onclick="incidentPreview(\'+id+\')">PDF-Vorschau</button>\':\'\')+(state.user.role===\'admin\'?\'<button class="primary" onclick="issueIncident(\'+id+\')">Freigeben</button>\':\'\')+\'<button class="secondary" onclick="deleteIncident(\'+id+\')">Entwurf löschen</button>\':issued?\'<button class="secondary" onclick="incidentPreview(\'+id+\')">Rechnung ansehen</button><button class="secondary" onclick="openIncidentMail(\'+id+\')">Rechnung senden</button><button class="primary" onclick="openIncidentPayment(\'+id+\')">Zahlung erfassen</button>\':\'\')+\'</div></div></details>\'}).join(\'\'):\'<p class="muted sponsor-empty">Keine Einsätze erfasst.</p>\';\n}\nasync function incidentPreview(id){\n const x=incidentById(id),dialog=$(\'#invoicePreviewDialog\');if(!x||dialog.open)return;\n const token=++invoicePreviewToken,base=\'/api/incidents/\'+Number(id)+\'/invoice\';\n invoicePreviewBase=base;\n $(\'#invoicePreviewTitle\').textContent=x.invoice_number?\'Einsatzrechnung\':\'Rechnungsentwurf\';\n $(\'#invoicePreviewCompany\').textContent=[x.payload.incident_number,x.payload.recipient].filter(Boolean).join(\' · \');\n $(\'#invoicePreviewLoading\').textContent=\'Rechnung wird geladen …\';$(\'#invoicePreviewLoading\').classList.remove(\'hidden\');\n $(\'#invoicePreviewFrame\').classList.add(\'hidden\');$(\'#invoicePreviewScroll\').classList.add(\'hidden\');\n $(\'#invoiceZoomToolbar\').classList.add(\'hidden\');$(\'#invoicePageControls\').classList.add(\'hidden\');\n $(\'#invoicePrintPreview\').classList.add(\'hidden\');\n $(\'#invoicePdfDownload\').href=base+\'.pdf?download=1\';$(\'#invoicePdfDownload\').classList.remove(\'hidden\');\n $(\'#invoiceMailOpen\').classList.toggle(\'hidden\',!x.invoice_number);\n dialog.showModal();await loadInvoicePage(1,token);\n}\nfunction incidentError(e){$(\'#incError\').textContent=e?.message||String(e)}\nfunction readIncLines(){\n incRows=$$(\'#incLines [data-inc-row]\').map((card,i)=>{const a={...incRows[i],_collapsed:card.tagName===\'DETAILS\'?!card.open:false,amount:card.dataset.amount??\'\'};card.querySelectorAll(\'[data-field]\').forEach(x=>a[x.dataset.field]=x.type===\'checkbox\'?x.checked:x.value);return a});\n}\nfunction incTariffOptions(){\n const q=$(\'#incTariffSearch\').value.toLowerCase();const items=(incTariff?.items||[]).filter(x=>(x.code+\' \'+x.name).toLowerCase().includes(q));\n $(\'#incTariffSelect\').innerHTML=[\'A\',\'B\',\'C\',\'D\',\'Sonstige\'].map(g=>{const a=items.filter(x=>x.group===g);return a.length?\'<optgroup label="\'+esc(g)+\'">\'+a.map(x=>\'<option value="\'+esc(x.code)+\'">\'+esc(x.code+\' · \'+x.name)+\'</option>\').join(\'\')+\'</optgroup>\':\'\'}).join(\'\');\n $(\'#incAddLine\').disabled=!items.length;\n}\nasync function loadIncTariff(){\n const token=++incLoading,day=$(\'#incDate\').value;incTariff=null;$(\'#incSave\').disabled=true;$(\'#incCalc\').disabled=true;$(\'#incTariffInfo\').textContent=\'Tarif wird geladen …\';incTariffOptions();\n try{const d=await api(\'/api/tariffs?date=\'+encodeURIComponent(day));if(token!==incLoading)return;incTariff=d.tariff;$(\'#incTariffInfo\').textContent=incTariff?incTariff.title+(incTariff.approved?\' · bestätigt\':\' · vor Freigabe bestätigen\'):\'Kein Tarif vorhanden.\';incTariffOptions();renderIncRows();$(\'#incSave\').disabled=!incTariff;$(\'#incCalc\').disabled=!incTariff}catch(e){if(token===incLoading)incidentError(e)}\n}\nfunction renderIncRows(){\n $(\'#incLines\').innerHTML=incRows.map((r,i)=>{const t=incTariff?.items.find(x=>x.code===r.code);if(!t)return \'<div class="sponsor-panel" data-inc-row="\'+i+\'">Unbekannte Position \'+esc(r.code)+\' <button type="button" data-inc-remove="\'+i+\'" class="secondary">Entfernen</button></div>\';\n const inp=(k,label,type=\'text\',extra=\'\')=>\'<label>\'+esc(label)+\'<input data-field="\'+k+\'" type="\'+type+\'" \'+extra+\' value="\'+esc(r[k]??(k===\'quantity\'?1:k===\'minutes\'?60:\'\'))+\'"></label>\';\n const check=(k,label)=>\'<label class="checkbox-line"><input type="checkbox" data-field="\'+k+\'" \'+(r[k]?\'checked\':\'\')+\'>\'+esc(label)+\'</label>\';\n return \'<details class="sponsor-panel inc-line" data-inc-row="\'+i+\'" data-amount="\'+esc(r.amount??\'\')+\'" \'+(r._collapsed?\'\':\'open\')+\'><summary class="inc-line-summary"><span><b>\'+esc(t.code+\' · \'+t.name)+\'</b><small class="inc-line-meta"></small></span><strong class="inc-line-amount"></strong><span class="sponsor-chevron"></span></summary><div class="inc-line-content"><div class="inc-line-actions"><small>\'+esc([t.rate!==\'\'?\'Tarif \'+euro(t.rate):\'\',t.flat!==\'\'?\'Pauschale \'+euro(t.flat):\'\'].filter(Boolean).join(\' · \'))+\'</small><button type="button" class="secondary compact" data-inc-remove="\'+i+\'" aria-label="Position entfernen">×</button></div><div class="form-grid">\'+inp(\'quantity\',\'Menge\',\'number\',\'min="\'+(t.mode===\'material\'?\'0.001\':\'1\')+\'" step="\'+(t.mode===\'material\'?\'0.001\':\'1\')+\'" max="100000" inputmode="\'+(t.mode===\'material\'?\'decimal\':\'numeric\')+\'" required\')+([\'hour\',\'daily\',\'lift\'].includes(t.mode)?inp(\'minutes\',\'Einsatzdauer (Minuten)\',\'number\',\'min="1" step="1" max="525600" inputmode="numeric" required\'):\'\')+(t.mode===\'material\'?inp(\'unit\',\'Einheit\'):\'\')+([\'manual\',\'minimum\',\'material\',\'option\',\'lift\'].includes(t.mode)?inp(\'manual_rate\',\'Tatsächlicher Aufwand je Einheit (€)\',\'number\',\'min="0" step=".01" inputmode="decimal"\'):\'\')+\'</div>\'+(t.mode===\'option\'?check(\'actual_cost\',\'Tatsächlichen Aufwand berechnen\'):\'\')+(t.code.startsWith(\'2.\')?check(\'standby\',\'Bereitstellung (60 %)\'):\'\')+(t.group===\'A\'&&!/^[12]\\./.test(t.code)?check(\'included\',\'Im Fahrzeugtarif enthalten (0 €)\'):\'\')+(t.group===\'A\'&&!t.code.startsWith(\'1.\')&&[\'hour\',\'daily\'].includes(t.mode)?check(\'loan\',\'Unbeschädigt rückgestellte Beistellung (Neuwertgrenze)\')+inp(\'replacement_value\',\'Neuwert je Einheit (€)\',\'number\',\'min="0" step=".01" inputmode="decimal"\'):\'\')+\'<label>Bemerkung / Nachweis<textarea data-field="note" maxlength="500" rows="2">\'+esc(r.note||\'\')+\'</textarea></label></div></details>\'\n }).join(\'\');\n $$(\'#incLines details\').forEach(card=>{updateLineSummary(card);if(!card.open&&card.dataset.amount===\'\')calculateLineSummary(card);card.addEventListener(\'toggle\',()=>{if(!card.open&&card.dataset.amount===\'\')calculateLineSummary(card)})});\n}\nfunction lineFields(card){\n const i=Number(card.dataset.incRow),raw={code:incRows[i]?.code};\n card.querySelectorAll(\'[data-field]\').forEach(x=>raw[x.dataset.field]=x.type===\'checkbox\'?x.checked:x.value);return raw;\n}\nfunction updateLineSummary(card){\n const raw=lineFields(card),t=incTariff?.items.find(x=>x.code===raw.code);\n const quantity=raw.quantity||\'—\',unit=t?.code.startsWith(\'1.\')?\'Person(en)\':t?.code.startsWith(\'2.\')?\'Fahrzeug(e)\':raw.unit||\'Stk.\';\n card.querySelector(\'.inc-line-meta\').textContent=quantity+\' \'+unit+(raw.minutes?\' · \'+raw.minutes+\' Min.\':\'\');\n card.querySelector(\'.inc-line-amount\').textContent=card.dataset.amount!==\'\'?euro(card.dataset.amount):\'—\';\n}\nasync function calculateLineSummary(card){\n const raw=lineFields(card),day=$(\'#incDate\').value,key=JSON.stringify(raw);\n if(card.dataset.pending===key)return;card.dataset.pending=key;\n try{\n  const {line}=await api(\'/api/incidents/line-preview\',{method:\'POST\',body:JSON.stringify({incident_date:day,line:raw})});\n  if(!card.isConnected||day!==$(\'#incDate\').value||key!==JSON.stringify(lineFields(card)))return;\n  card.dataset.amount=line.amount;updateLineSummary(card);\n }catch(e){if(card.isConnected&&key===JSON.stringify(lineFields(card)))card.querySelector(\'.inc-line-amount\').textContent=\'Prüfen\'}finally{if(card.dataset.pending===key)delete card.dataset.pending}\n}\n$(\'#incLines\').addEventListener(\'input\',e=>{const card=e.target.closest(\'details[data-inc-row]\');if(card){card.dataset.amount=\'\';updateLineSummary(card)}});\n$(\'#incLines\').addEventListener(\'invalid\',e=>{const card=e.target.closest(\'details[data-inc-row]\');if(card)card.open=true},true);\nfunction openIncident(id){\n const x=id?incidentById(id):null;if(x&&x.status!==\'Entwurf\')return;\n $(\'#incidentForm\').reset();$(\'#incidentId\').value=x?.id||\'\';$(\'#incidentTitle\').textContent=x?\'Einsatz bearbeiten\':\'Einsatz erfassen\';$(\'#incError\').textContent=\'\';$(\'#incCalculation\').textContent=\'\';$(\'#incTariffSearch\').value=\'\';\n const p=x?.payload||{};for(const [k,v] of Object.entries(incFields))$(\'#\'+v).value=p[k]??(k===\'incident_date\'?(state.year===Number(localDate().slice(0,4))?localDate():state.year+\'-01-01\'):k===\'chargeable\'?\'unreviewed\':\'\');\n $(\'#incReviewed\').checked=!!p.reviewed;incRows=(p.lines||[]).map(l=>({...l,_collapsed:true}));$(\'#incLines\').innerHTML=\'\';$(\'#incidentDialog\').showModal();loadIncTariff();\n}\nfunction incPayload(){if(!incTariff)throw new Error(\'Zuerst einen verfügbaren Tarif laden.\');readIncLines();const d={lines:incRows,reviewed:$(\'#incReviewed\').checked};for(const [k,v] of Object.entries(incFields))d[k]=$(\'#\'+v).value;return d}\n$(\'#newIncident\').onclick=()=>openIncident();\n$(\'#incidentClose\').onclick=$(\'#incCancel\').onclick=()=>$(\'#incidentDialog\').close();\n$(\'#incidentSearch\').oninput=$(\'#incidentFilter\').onchange=incidentList;\n$(\'#incDate\').onchange=()=>{readIncLines();incRows.forEach(r=>r.amount=\'\');$(\'#incCalculation\').textContent=\'\';loadIncTariff()};\n$(\'#incTariffSearch\').oninput=incTariffOptions;\n$(\'#incAddLine\').onclick=()=>{readIncLines();const code=$(\'#incTariffSelect\').value;if(code){incRows.push({code,quantity:1,minutes:60,note:\'\',_collapsed:false});renderIncRows();$(\'#incCalculation\').textContent=\'\'}};\n$(\'#incLines\').onclick=e=>{const b=e.target.closest(\'[data-inc-remove]\');if(!b)return;readIncLines();incRows.splice(Number(b.dataset.incRemove),1);renderIncRows();$(\'#incCalculation\').textContent=\'\'};\n$(\'#incidentForm\').oninput=()=>$(\'#incCalculation\').textContent=\'\';\n$(\'#incCalc\').onclick=async()=>{if(!$(\'#incidentForm\').reportValidity())return;try{const d=await api(\'/api/incidents/calculate\',{method:\'POST\',body:JSON.stringify(incPayload())});d.payload.lines.forEach((line,i)=>{const card=$(\'#incLines [data-inc-row=+i+]\');if(card?.matches(\'details\')){card.dataset.amount=line.amount;updateLineSummary(card)}});$(\'#incCalculation\').innerHTML=d.payload.lines.map(l=>\'<div class="inc-breakdown"><b>\'+esc(l.code+\' \'+l.name)+\'</b><small>\'+esc(l.basis)+\'</small><strong>\'+esc(euro(l.amount))+\'</strong></div>\').join(\'\')+\'<h3>Gesamt \'+esc(euro(d.payload.total))+\'</h3>\';$(\'#incError\').textContent=\'\'}catch(e){incidentError(e)}};\n$(\'#incidentForm\').onsubmit=async e=>{e.preventDefault();const id=$(\'#incidentId\').value,btn=$(\'#incSave\');if(btn.disabled)return;btn.disabled=true;try{const p=incPayload();await api(id?\'/api/incidents/\'+id:\'/api/incidents\',{method:id?\'PUT\':\'POST\',body:JSON.stringify(p)});$(\'#incidentDialog\').close();if(Number(p.incident_date.slice(0,4))!==state.year)await switchYear(Number(p.incident_date.slice(0,4)));else await refresh();toast(\'Einsatz gespeichert\')}catch(e){incidentError(e)}finally{btn.disabled=false}};\nasync function issueIncident(id){if(!confirm(\'Geprüften Einsatz verbindlich freigeben? Die Rechnung und Tarifdaten bleiben danach unverändert.\'))return;try{await api(\'/api/incidents/\'+id+\'/issue\',{method:\'POST\',body:JSON.stringify({confirmed:true})});await refresh();toast(\'Einsatz freigegeben\')}catch(e){alert(e.message)}}\nasync function deleteIncident(id){if(!confirm(\'Diesen Einsatzentwurf löschen?\'))return;try{await api(\'/api/incidents/\'+id,{method:\'DELETE\'});await refresh()}catch(e){alert(e.message)}}\nfunction openIncidentPayment(id){const x=incidentById(id);$(\'#incPaymentId\').value=id;$(\'#incReceived\').max=x.total;$(\'#incReceived\').value=x.received;$(\'#incPaymentDate\').value=x.payment_date||localDate();$(\'#incPaymentTotal\').textContent=\'Rechnungsbetrag: \'+euro(x.total);$(\'#incPaymentError\').textContent=\'\';$(\'#incidentPaymentDialog\').showModal()}\n$(\'#incPaymentClose\').onclick=()=>$(\'#incidentPaymentDialog\').close();\n$(\'#incPayFull\').onclick=()=>$(\'#incReceived\').value=$(\'#incReceived\').max;\n$(\'#incidentPaymentForm\').onsubmit=async e=>{e.preventDefault();const btn=e.submitter;if(btn?.disabled)return;if(btn)btn.disabled=true;try{await api(\'/api/incidents/\'+$(\'#incPaymentId\').value+\'/payment\',{method:\'POST\',body:JSON.stringify({received:$(\'#incReceived\').value,payment_date:$(\'#incPaymentDate\').value})});$(\'#incidentPaymentDialog\').close();await refresh()}catch(e){$(\'#incPaymentError\').textContent=e.message}finally{if(btn)btn.disabled=false}};\nasync function openIncidentMail(id){if(mailDraftLoading||mailSending)return;mailDraftLoading=true;try{const base=\'/api/incidents/\'+id+\'/invoice\',{draft}=await api(base+\'-mail\');mailInvoiceBase=base;mailRevision=null;$(\'#documentMailTitle\').textContent=\'Einsatzrechnung per E-Mail\';$(\'#mailSend\').textContent=\'Rechnung senden\';$(\'#mailTo\').value=draft.recipient;$(\'#mailSubject\').value=draft.subject;$(\'#mailBody\').value=draft.body;$(\'#mailAttachment\').innerHTML=draft.filename?\'<a href="\'+base+\'.pdf" target="_blank" rel="noopener">\'+esc(draft.filename)+\'</a>\':\'Kein Anhang\';$(\'#mailFrom\').textContent=draft.sender?\'Von: \'+draft.sender:\'\';$(\'#mailStatus\').textContent=draft.configured?\'Bitte Rechnung und Empfänger prüfen.\':\'SMTP in den Einstellungen einrichten.\';$(\'#mailSend\').disabled=!draft.configured;$(\'#invoiceMailDialog\').showModal()}catch(e){alert(e.message)}finally{mailDraftLoading=false}}\nfunction renderIncidentFinance(){\n const a=incidentTotals(),d=state.dashboard||{},t=donationTotals();$(\'#heroIncidents\').textContent=euro(a.received);const drafts=(state.incidents||[]).filter(x=>x.status===\'Entwurf\');$(\'#heroDraftAmount\').textContent=euro(drafts.reduce((n,x)=>n+Number(x.total||0),0));$(\'#heroDraftCount\').textContent=drafts.length+(drafts.length===1?\' Entwurf\':\' Entwürfe\');$(\'#heroDraftCard\').classList.toggle(\'has-drafts\',drafts.length>0);$(\'#incidentReceivedStat\').textContent=euro(a.received);$(\'#incidentOpenStat\').textContent=euro(a.open);\n $(\'#incidentTasks\').innerHTML=(state.incidents||[]).filter(x=>x.invoice_number&&x.open>0).map(x=>\'<button class="recent-item" onclick="jumpIncident(\'+x.id+\')"><span><b>\'+esc(x.payload.recipient||x.payload.incident_number)+\'</b><small>\'+esc(x.due_date?\'Fällig am \'+sponsorDate(x.due_date):\'Zahlung offen\')+\'</small></span><span class="badge warn">\'+esc(euro(x.open))+\'</span></button>\').join(\'\')||\'<p class="muted">Keine offenen Einsatzrechnungen.</p>\';\n const report=[[\'Sponsoring erhalten\',d.paid||0],[\'Sponsoring offen\',d.open||0],[\'Geldspenden erhalten\',t.received],[\'Geldspenden offen\',t.open],[\'Einsatzrechnungen gesamt\',a.total],[\'Einsatzrechnungen erhalten\',a.received],[\'Einsatzrechnungen offen\',a.open],[\'Gesamter Geldeingang\',(d.paid||0)+t.received+a.received]];\n $(\'#financeReport\').innerHTML=\'<p>\'+a.count+\' Einsätze · \'+a.issued+\' freigegebene Rechnungen</p>\'+report.map(([k,v])=>\'<div class="inc-report-row"><span>\'+esc(k)+\'</span><b>\'+esc(euro(v))+\'</b></div>\').join(\'\');\n}\nfunction showIncidentDrafts(){$(\'#incidentSearch\').value=\'\';$(\'#incidentFilter\').value=\'Entwurf\';incidentList();setView(\'incidents\')}\n$(\'#heroDraftCard\').onclick=showIncidentDrafts;\n$(\'#heroDraftCard\').onkeydown=e=>{if(e.key===\'Enter\'||e.key===\' \'){e.preventDefault();showIncidentDrafts()}};\nfunction jumpIncident(id){$(\'#incidentSearch\').value=\'\';$(\'#incidentFilter\').value=\'\';incidentList();setView(\'incidents\');const node=$(\'#incidentList [data-incident="\'+id+\'"]\');if(node){node.open=true;node.scrollIntoView({block:\'start\'})}}\n$(\'#reportAnnual\').onclick=()=>$(\'#printAnnual\').click();\n$(\'#reportIncidentCsv\').onclick=()=>location.href=\'/api/incidents.csv?year=\'+state.year;\n$(\'#zipIncidents\').onclick=()=>location.href=\'/api/incidents.zip?year=\'+state.year;\n$(\'#reportPrint\').onclick=()=>{const w=window.open(\'\',\'_blank\');if(!w)return;w.document.write(\'<html><meta charset="utf-8"><title>Finanzübersicht \'+state.year+\'</title><style>body{font:16px Arial;max-width:750px;margin:40px auto}.inc-report-row{display:flex;justify-content:space-between;padding:10px;border-bottom:1px solid #ccc}</style><h1>FFNDF – Finanzübersicht \'+state.year+\'</h1>\'+$(\'#financeReport\').innerHTML+\'</html>\');w.document.close();w.print()};\nasync function loadTariffSettings(){\n const admin=state.user?.role===\'admin\';$(\'#tariffCard\').classList.toggle(\'hidden\',!admin);$(\'#incidentArchiveCard\').classList.toggle(\'hidden\',!admin);if(!admin)return;\n if(!$(\'#tariffDate\').value)$(\'#tariffDate\').value=localDate();\n try{const d=await api(\'/api/tariffs?date=\'+$(\'#tariffDate\').value);tariffSettings=d.tariff;$(\'#tariffInfo\').innerHTML=d.versions.map(v=>\'<p><b>\'+esc(v.title)+\'</b><br>\'+esc(sponsorDate(v.effective))+\' · \'+(v.approved?\'Bestätigt\':\'Nicht bestätigt\')+\'</p>\').join(\'\');$(\'#tariffApprove\').disabled=!tariffSettings||!!tariffSettings.approved;$(\'#tariffRates\').innerHTML=(tariffSettings?.items||[]).map(x=>\'<div class="sponsor-panel" data-tariff-code="\'+esc(x.code)+\'"><b>\'+esc(x.code+\' \'+x.name)+\'</b><div class="form-grid">\'+[\'rate\',\'flat\'].map(k=>x[k]!==\'\'?\'<label>\'+(k===\'rate\'?\'Tarif (€)\':\'Pauschale (€)\')+\'<input type="number" min="0" step=".01" inputmode="decimal" required data-rate="\'+k+\'" value="\'+esc(x[k])+\'"></label>\':\'\').join(\'\')+\'</div></div>\').join(\'\');$(\'#tariffError\').textContent=\'\'}catch(e){$(\'#tariffError\').textContent=e.message}\n}\n$(\'#tariffDate\').onchange=loadTariffSettings;\n$(\'#tariffApprove\').onclick=async()=>{if(!tariffSettings||!confirm(\'Bestätigen, dass diese Tarifversion für die örtliche Abrechnung rechtlich anwendbar ist?\'))return;try{await api(\'/api/tariffs/\'+tariffSettings.id+\'/approve\',{method:\'POST\',body:JSON.stringify({confirmed:true})});await loadTariffSettings()}catch(e){$(\'#tariffError\').textContent=e.message}};\n$(\'#tariffForm\').onsubmit=async e=>{e.preventDefault();if(!tariffSettings)return;try{const items=$$(\'#tariffRates [data-tariff-code]\').map(el=>{const t={code:el.dataset.tariffCode,rate:\'\',flat:\'\'};el.querySelectorAll(\'[data-rate]\').forEach(x=>t[x.dataset.rate]=x.value);return t});const d={base_id:tariffSettings.id,effective:$(\'#tariffEffective\').value,title:$(\'#tariffTitle\').value,source:$(\'#tariffSource\').value,items};await api(\'/api/tariffs\',{method:\'POST\',body:JSON.stringify(d)});$(\'#tariffDate\').value=d.effective;await loadTariffSettings();toast(\'Neue Tarifversion gespeichert – Gültigkeit noch bestätigen\')}catch(e){$(\'#tariffError\').textContent=e.message}};\n\n$(\'#sponsorsBody\').addEventListener(\'click\',e=>{\n const summary=e.target.closest(\'summary.sponsor-summary\');if(!summary)return;\n const item=summary.parentElement;if(!item.matches(\'.sponsor-entry\'))return;\n e.preventDefault();const opening=!item.open;\n $$(\'#sponsorsBody details[open]\').forEach(x=>x.open=false);item.open=opening;\n if(opening)requestAnimationFrame(()=>{const r=summary.getBoundingClientRect();if(r.top<0||r.top>innerHeight-70)summary.scrollIntoView({block:\'start\',behavior:\'smooth\'})});\n});\n$(\'#overviewUpload\').onclick=()=>$(\'#overviewFile\').click();\n$(\'#overviewFile\').onchange=async()=>{const f=$(\'#overviewFile\').files[0];$(\'#overviewFile\').value=\'\';if(!f||state.overview?.locked||festDirty)return;if(f.size>LOGO_MAX_BYTES){toast(\'PDF maximal 10 MB.\');return}if(!confirm(\'Fertige Sponsoringübersicht als neue Vorschau hochladen?\'))return;\n const y=state.year,body=new FormData();body.append(\'pdf\',f);try{const d=await api(\'/api/fest/\'+y+\'/overview/upload\',{method:\'POST\',body,headers:{\'X-FFNDF-Upload\':\'1\'}});if(y===state.year){await reloadOverview();toast(\'PDF-Version \'+d.revision+\' hochgeladen. Bitte kontrollieren und freigeben.\')}}catch(e){toast(e.message)}};\n\nlet planEditorYear=null,planEventDraft=[],planBulk=[],planBusy=false;\nconst planFixed={start:\'Sponsoringstart\',request:\'Anfragen versenden\',cutoff:\'Letzter Zahlungseingang\',close:\'Sponsoringabschluss\'};\nconst planKinds=[\'Bestellung\',\'Druck\',\'Start\',\'Ende\',\'Sonstiges\'];\nconst planTitles={request:\'Sponsoringanfragen\',followup:\'Rückfragen bei fehlender Zusage\',reminder1:\'1. Zahlungserinnerung\',reminder2:\'2. Zahlungserinnerung\'};\nfunction daysBefore(day,n){if(!day)return \'\';const d=new Date(day+\'T12:00:00Z\');d.setUTCDate(d.getUTCDate()-Number(n));return d.toISOString().slice(0,10)}\nfunction planDue(k){const p=state.plan||{};return k===\'request\'?p.request:k===\'followup\'?state.fest?.sponsor_deadline:daysBefore(p.cutoff,p[k]|| (k===\'reminder1\'?14:7))}\nfunction planCandidates(k){\n const due=planDue(k),today=localDate();if(!due||today<due||(state.plan?.cutoff&&today>state.plan.cutoff))return [];\n return state.sponsors.filter(s=>!s.plan_mail?.[k]&&(k===\'request\'?s.status===\'Noch nicht angefragt\'&&!s.request_sent_at:k===\'followup\'?s.status===\'Angefragt\':isConfirmed(s)&&s.invoice_sent_at&&missing(s)>0&&today<=state.plan.cutoff));\n}\nfunction planMilestones(){\n const p=state.plan||{},f=state.fest||{};\n const rows=Object.entries(planFixed).map(([k,title])=>({title,date:p[k],done:(p.done_fixed||[]).includes(k)}));\n rows.push({title:\'Rückmeldefrist\',date:f.sponsor_deadline,done:!!f.sponsor_deadline&&localDate()>=f.sponsor_deadline&&!planCandidates(\'followup\').length},{title:\'1. Zahlungserinnerung\',date:planDue(\'reminder1\'),done:!!planDue(\'reminder1\')&&localDate()>=planDue(\'reminder1\')&&!planCandidates(\'reminder1\').length},{title:\'2. Zahlungserinnerung\',date:planDue(\'reminder2\'),done:!!planDue(\'reminder2\')&&localDate()>=planDue(\'reminder2\')&&!planCandidates(\'reminder2\').length},{title:\'Feuerwehrfest\',date:f.start_date});\n if(f.monitor_start_date&&!p.events?.some(e=>e.benefit===\'Monitorwerbung\'&&e.kind===\'Start\'))rows.push({title:\'Monitorwerbung starten\',date:f.monitor_start_date});\n return rows.concat((p.events||[]).map(e=>({...e,title:e.title+(e.benefit?\' · \'+e.benefit:\'\')+\' · \'+e.kind}))).filter(e=>e.date).sort((a,b)=>a.date.localeCompare(b.date))\n}\nfunction planDate(id,v){$(\'#\'+id).value=v||\'\'}\nfunction fillPlanEditor(p){\n planEditorYear=state.year;planDate(\'planStart\',p.start);planDate(\'planRequest\',p.request);planDate(\'planCutoff\',p.cutoff);planDate(\'planClose\',p.close);\n $(\'#planFixedDone\').innerHTML=Object.entries(planFixed).map(([k,title])=>\'<label class="work-check"><input type="checkbox" value="\'+k+\'" \'+((p.done_fixed||[]).includes(k)?\'checked\':\'\')+\'> \'+esc(title)+\' erledigt</label>\').join(\'\');$(\'#planReminder1\').value=p.reminder1??14;$(\'#planReminder2\').value=p.reminder2??7;planEventDraft=JSON.parse(JSON.stringify(p.events||[]));drawPlanEvents();\n $(\'#planCopyYear\').innerHTML=(state.years||[]).filter(y=>y!==state.year).map(y=>\'<option>\'+y+\'</option>\').join(\'\');\n $(\'#planCopy\').disabled=!$(\'#planCopyYear\').value;\n}\nfunction drawPlanEvents(){\n $(\'#planEvents\').innerHTML=planEventDraft.map((e,i)=>\'<div class="sponsor-panel plan-event" data-plan-event="\'+i+\'"><div class="form-grid"><label>Termin<input data-k="title" maxlength="180" required value="\'+esc(e.title||\'\')+\'"></label><label>Datum<input data-k="date" type="date" required value="\'+esc(e.date||\'\')+\'"></label><label>Werbeleistung<select data-k="benefit">\'+[\'\',...new Set([...(state.catalog||[]),e.benefit].filter(Boolean))].map(x=>\'<option value="\'+esc(x)+\'" \'+(x===e.benefit?\'selected\':\'\')+\'>\'+esc(x||\'Keiner zugeordnet\')+\'</option>\').join(\'\')+\'</select></label><label>Art<select data-k="kind">\'+planKinds.map(x=>\'<option \'+(x===e.kind?\'selected\':\'\')+\'>\'+x+\'</option>\').join(\'\')+\'</select></label></div><div class="row2"><label class="work-check"><input data-k="done" type="checkbox" \'+(e.done?\'checked\':\'\')+\'> Erledigt</label><button type="button" class="secondary compact" data-plan-remove="\'+i+\'">Entfernen</button></div></div>\').join(\'\')\n}\nfunction readPlanEvents(){planEventDraft=$$(\'#planEvents [data-plan-event]\').map(el=>Object.fromEntries([...el.querySelectorAll(\'[data-k]\')].map(i=>[i.dataset.k,i.type===\'checkbox\'?i.checked:i.value])))}\n$(\'#planAddEvent\').onclick=()=>{readPlanEvents();planEventDraft.push({title:\'\',date:\'\',benefit:\'\',kind:\'Sonstiges\',done:false});drawPlanEvents()};\n$(\'#planEvents\').onclick=e=>{const b=e.target.closest(\'[data-plan-remove]\');if(!b)return;readPlanEvents();planEventDraft.splice(Number(b.dataset.planRemove),1);drawPlanEvents()};\n$(\'#planCopy\').onclick=async()=>{if(!confirm(\'Zeitplan des Vorlagenjahres übernehmen? Termine werden ins Zieljahr verschoben und erst mit Speichern übernommen.\'))return;try{const d=await api(\'/api/sponsor-plan/\'+state.year+\'/copy\',{method:\'POST\',body:JSON.stringify({source:Number($(\'#planCopyYear\').value)})});fillPlanEditor(d.plan);$(\'#planMessage\').textContent=\'Vorlage geladen. Termine prüfen und speichern.\'}catch(e){$(\'#planMessage\').textContent=e.message}};\n$(\'#planForm\').onsubmit=async e=>{e.preventDefault();readPlanEvents();const year=state.year,plan={start:$(\'#planStart\').value,request:$(\'#planRequest\').value,cutoff:$(\'#planCutoff\').value,close:$(\'#planClose\').value,reminder1:Number($(\'#planReminder1\').value),reminder2:Number($(\'#planReminder2\').value),events:planEventDraft,done_fixed:$$(\'#planFixedDone input:checked\').map(i=>i.value)};try{await api(\'/api/sponsor-plan/\'+year,{method:\'PUT\',body:JSON.stringify({plan})});await refresh();if(year===state.year){fillPlanEditor(state.plan);$(\'#planMessage\').textContent=\'Zeitplan gespeichert.\'}}catch(e){$(\'#planMessage\').textContent=e.message}};\nfunction planRow(title,detail,action=\'\'){return \'<div class="plan-row"><span><b>\'+esc(title)+\'</b><small>\'+esc(detail)+\'</small></span>\'+action+\'</div>\'}\nfunction renderSponsoringPlan(){\n if(!state.plan)return;if(planEditorYear!==state.year)fillPlanEditor(state.plan);\n const today=localDate(),rows=planMilestones(),next=rows.find(e=>e.date>=today&&!e.done);\n $(\'#planNext\').textContent=next?\'Nächster Termin: \'+next.title+\' · \'+Math.round((new Date(next.date+\'T12:00:00Z\')-new Date(today+\'T12:00:00Z\'))/86400000)+\' Tage\':\'Keine bevorstehenden Termine eingetragen.\';\n $(\'#planTimeline\').innerHTML=rows.length?rows.map(e=>planRow(e.title,sponsorDate(e.date),\'<span class="badge \'+(e.done?\'ok\':e.date<today?\'warn\':\'\')+\'">\'+(e.done?\'Erledigt\':e.date<today?\'Vergangen\':e.date===today?\'Heute\':\'Geplant\')+\'</span>\')).join(\'\'):\'<p class="muted">Noch kein Zeitplan.</p>\';\n const invoices=state.sponsors.filter(s=>isConfirmed(s)&&!s.invoice_sent_at&&!s.plan_excluded).sort((a,b)=>Number(b.early_invoice)-Number(a.early_invoice));\n const logos=state.sponsors.filter(s=>isConfirmed(s)&&!s.logo_confirmed&&!s.plan_excluded);\n const excluded=state.sponsors.filter(s=>s.plan_excluded),pending=state.sponsors.filter(s=>isConfirmed(s)&&!s.plan_excluded&&benefitLines(s.benefits).some(x=>!(s.completed_benefits||[]).includes(x)));\n const mailRows=Object.entries(planTitles).map(([k,title])=>{const eligible=planCandidates(k),due=planDue(k);return planRow(title,(due?sponsorDate(due):\'Noch kein Termin\')+\' · \'+eligible.length+\' fällig\',\'<button type="button" class="secondary compact" onclick="preparePlanBulk(&quot;\'+k+\'&quot;)" \'+(eligible.length?\'\':\'disabled\')+\'>Vorbereiten</button>\')}).join(\'\');\n const uncertain=state.sponsors.flatMap(s=>Object.entries(s.plan_mail||{}).filter(([k,v])=>v===\'uncertain\'||v===\'pending\').map(([k,v])=>planRow(s.company,planTitles[k]+\' · Versand prüfen\',\'<button class="secondary compact" onclick="resolvePlanMail(\'+s.id+\',&quot;\'+k+\'&quot;)">Prüfen</button>\'))).join(\'\');\n $(\'#planQueues\').innerHTML=mailRows+\'<h3>Dankesmails mit Rechnung (\'+invoices.length+\')</h3>\'+(invoices.length?invoices.map(s=>planRow(s.company,s.early_invoice?\'Priorität · früh abrechnen\':\'Zusage erhalten\',\'<button type="button" class="secondary compact" onclick="openPlanInvoice(\'+s.id+\')">Dank &amp; Rechnung</button>\')).join(\'\'):\'<p class="muted">Keine offenen Dankesmails.</p>\')+\'<h3>Logoabklärung (\'+logos.length+\')</h3>\'+logos.map(s=>planRow(s.company,s.logo_received?\'Bestätigung offen\':\'Logo fehlt\',\'<button type="button" class="secondary compact" onclick="editSponsor(\'+s.id+\')">Öffnen</button>\')).join(\'\')+\'<h3>Abschlusskontrolle</h3>\'+planRow(\'Offene Werbeleistungen\',pending.length+\' Sponsoren\')+planRow(\'Zahlungsschluss verpasst\',excluded.length+\' Sponsoren\')+uncertain;\n $(\'#planExcluded\').innerHTML=excluded.length?\'<h3>Vom Werbeplan ausgeschlossen</h3>\'+excluded.map(s=>planRow(s.company,missing(s)>0?euro(missing(s))+\' offen\':\'Verspätet bezahlt\',\'<button type="button" class="secondary compact" onclick="editSponsor(\'+s.id+\')">Ausnahme</button>\')).join(\'\'):\'\';\n $(\'#planTasks\').innerHTML=rows.filter(e=>e.date<=today&&!e.done&&e.title!==\'Feuerwehrfest\').slice(-8).map(e=>planRow(e.title,sponsorDate(e.date))).join(\'\')+planRow(\'Dank & Rechnung\',invoices.length+\' offen · \'+invoices.filter(s=>s.early_invoice).length+\' priorisiert\')+planRow(\'Logoabklärung\',logos.length+\' offen\')+planRow(\'E-Mail-Versand\',Object.keys(planTitles).reduce((n,k)=>n+planCandidates(k).length,0)+\' fällig\');\n}\n$(\'#planGo\').onclick=()=>setView(\'festival\');\n$(\'#planDuDefault\').onclick=async()=>{if(!confirm(\'Alle Sponsoren mit Ansprechpartner in diesem Festjahr auf Du umstellen? Persönliche Sie-Ausnahmen anschließend einzeln einstellen.\'))return;try{const d=await api(\'/api/sponsor-plan/\'+state.year+\'/du-default\',{method:\'POST\',body:\'{"confirmed":true}\'});await refresh();toast(d.count+\' Kontakte umgestellt.\')}catch(e){toast(e.message)}};\nwindow.openPlanInvoice=async id=>{if(mailDraftLoading||mailSending)return;const s=state.sponsors.find(x=>x.id===id);if(!s)return;if(!s.invoice_number&&!confirm(\'Rechnung für \'+s.company+\' erstellen und Dankesmail vorbereiten?\'))return;\n mailDraftLoading=true;try{await ensureInvoice(s);const base=\'/api/sponsors/\'+id+\'/invoice\',{draft}=await api(base+\'-mail\');mailInvoiceBase=base;mailRevision=null;$(\'#documentMailTitle\').textContent=\'Dank & Rechnung\';$(\'#mailSend\').textContent=\'Rechnung senden\';$(\'#mailTo\').value=draft.recipient;$(\'#mailSubject\').value=draft.subject;$(\'#mailBody\').value=draft.body;$(\'#mailAttachment\').textContent=[draft.filename,draft.logo_filename].filter(Boolean).join(\' · \');$(\'#mailFrom\').textContent=draft.sender?\'Von: \'+draft.sender:\'\';$(\'#mailStatus\').textContent=\'Empfänger, Rechnung und Logo prüfen.\';$(\'#mailSend\').disabled=!draft.configured;$(\'#invoiceMailDialog\').showModal()}catch(e){toast(e.message)}finally{mailDraftLoading=false}};\nwindow.resolvePlanMail=async(id,kind)=>{const sent=confirm(\'Hast du im Postfach überprüft, dass diese E-Mail tatsächlich gesendet wurde? OK = gesendet; Abbrechen = weitere Abfrage.\');if(!sent&&!confirm(\'Hast du geprüft, dass die E-Mail NICHT gesendet wurde? Erneuten Versand freigeben?\'))return;try{await api(\'/api/sponsors/\'+id+\'/plan-mail-resolve\',{method:\'POST\',body:JSON.stringify({kind,sent})});await refresh()}catch(e){toast(e.message)}};\nwindow.preparePlanBulk=async kind=>{\n if(planBusy)return;const candidates=planCandidates(kind),dialog=$(\'#planMailDialog\');if(!candidates.length)return;\n planBusy=true;planBulk=[];$(\'#planMailTitle\').textContent=planTitles[kind];$(\'#planMailRows\').innerHTML=\'\';$(\'#planMailStatus\').textContent=\'Entwürfe werden vorbereitet …\';$(\'#planMailSend\').disabled=true;dialog.showModal();\n try{\n  for(const s of candidates){if(!dialog.open)break;try{const base=\'/api/sponsors/\'+s.id+\'/document/\'+kind,{draft}=await api(base+\'-mail\');planBulk.push({id:s.id,name:s.company,base,kind,draft})}catch(e){planBulk.push({id:s.id,name:s.company,error:e.message})}}\n  $(\'#planMailRows\').innerHTML=planBulk.map((x,i)=>x.error?planRow(x.name,x.error):\'<details class="sponsor-panel plan-mail" data-bulk="\'+i+\'"><summary><label class="work-check"><input type="checkbox" data-bulk-select \'+(x.draft.configured&&x.draft.recipient?\'checked\':\'disabled\')+\'> \'+esc(x.name)+\'</label><small>\'+esc(x.draft.recipient||\'E-Mail fehlt\')+\'</small></summary><label>Empfänger<input type="email" data-bulk-field="recipient" value="\'+esc(x.draft.recipient)+\'"></label><label>Betreff<input data-bulk-field="subject" maxlength="300" value="\'+esc(x.draft.subject)+\'"></label><label>Nachricht<textarea data-bulk-field="body" rows="7">\'+esc(x.draft.body)+\'</textarea></label><small>\'+esc(x.draft.filename||\'Kein Anhang\')+\'</small></details>\').join(\'\');\n  $(\'#planMailStatus\').textContent=\'Jeden Entwurf aufklappen und prüfen. Nur ausgewählte Empfänger werden einzeln angeschrieben.\';$(\'#planMailSend\').disabled=!planBulk.some(x=>x.draft?.configured&&x.draft.recipient);\n }finally{planBusy=false}\n};\n$(\'#planMailClose\').onclick=()=>{if(!planBusy)$(\'#planMailDialog\').close()};\n$(\'#planMailDialog\').addEventListener(\'cancel\',e=>{if(planBusy)e.preventDefault()});\n$(\'#planMailSend\').onclick=async()=>{\n if(planBusy)return;const selected=$$(\'#planMailRows [data-bulk]\').filter(el=>el.querySelector(\'[data-bulk-select]\').checked).map(el=>({entry:planBulk[Number(el.dataset.bulk)],el,data:Object.fromEntries([...el.querySelectorAll(\'[data-bulk-field]\')].map(x=>[x.dataset.bulkField,x.value]))}));\n if(!selected.length||!confirm(selected.length+\' einzeln adressierte E-Mails jetzt versenden?\'))return;\n planBusy=true;$(\'#planMailSend\').disabled=true;let done=0;\n try{for(const x of selected){$(\'#planMailStatus\').textContent=\'Versand \'+(done+1)+\' / \'+selected.length+\' …\';const r=await api(x.entry.base+\'-mail\',{method:\'POST\',body:JSON.stringify({...x.data,revision:x.entry.draft.revision,plan_batch:true})});done++;x.el.querySelector(\'[data-bulk-select]\').checked=false;x.el.querySelector(\'[data-bulk-select]\').disabled=true;if(r.warning)throw new Error(r.warning)}\n $(\'#planMailStatus\').textContent=done+\' E-Mails vom Mailserver angenommen.\';\n }catch(e){$(\'#planMailStatus\').textContent=done+\' angenommen. Versand gestoppt: \'+e.message+\' Bitte Postfach prüfen.\'}finally{planBusy=false;try{await refresh()}catch{}}\n};\n\n// Local members, with independent accounts and explicit admin-only actions.\nlet memberRows=[],memberLoadToken=0,memberBusy=false;\nfunction memberRoleLabel(role){return ({admin:\'Administrator\',commander:\'Kommandant\',treasurer:\'Kassier\',user:\'Mitglied\'})[role]||\'Mitglied\'}\nasync function loadMembers(){\n const allowed=state.user?.role===\'admin\',owner=state.user?.id,token=++memberLoadToken;\n $(\'#membersCard\').classList.toggle(\'hidden\',!allowed);if(!allowed)return;\n $(\'#membersStatus\').textContent=\'Mitglieder werden geladen …\';\n try{\n  const result=await api(\'/api/members\');if(token!==memberLoadToken||state.user?.id!==owner)return;\n  memberRows=result.members||[];$(\'#membersStatus\').textContent=\'\';\n  $(\'#memberList\').innerHTML=memberRows.map(m=>\'<div class="member-row"><div><b>\'+esc(m.display_name)+\'</b><small>\'+esc(m.email)+\'</small><small>\'+esc(memberRoleLabel(m.role))+(m.active?\'\':\' · Deaktiviert\')+\'</small></div>\'+(m.role===\'admin\'?\'<span class="muted">Geschützt</span>\':\'<button type="button" class="secondary" data-member-edit="\'+Number(m.id)+\'">Bearbeiten</button>\')+\'</div>\').join(\'\');\n }catch(e){if(token===memberLoadToken&&state.user?.id===owner)$(\'#membersStatus\').textContent=e.message}\n}\nfunction editMember(m=null){\n if(state.user?.role!==\'admin\'||memberBusy)return;\n $(\'#memberForm\').reset();$(\'#memberId\').value=m?.id||\'\';$(\'#memberName\').value=m?.display_name||\'\';$(\'#memberEmail\').value=m?.email||\'\';$(\'#memberRole\').value=m?.role||\'commander\';$(\'#memberActive\').checked=m?!!m.active:true;$(\'#memberActiveWrap\').classList.toggle(\'hidden\',!m);\n $(\'#memberPasswordLabel\').textContent=m?\'Neues Passwort (optional)\':\'Startpasswort\';$(\'#memberPassword\').required=!m;$(\'#memberFormTitle\').textContent=m?\'Mitglied bearbeiten\':\'Mitglied hinzufügen\';$(\'#memberForm\').classList.remove(\'hidden\');$(\'#memberName\').focus();\n}\n$(\'#memberAdd\').onclick=()=>editMember();\n$(\'#memberList\').addEventListener(\'click\',e=>{const b=e.target.closest(\'[data-member-edit]\');if(b){const m=memberRows.find(x=>x.id===Number(b.dataset.memberEdit));if(m)editMember(m)}});\n$(\'#memberCancel\').onclick=()=>{if(memberBusy)return;$(\'#memberForm\').reset();$(\'#memberForm\').classList.add(\'hidden\')};\n$(\'#memberForm\').addEventListener(\'submit\',async e=>{\n e.preventDefault();if(memberBusy||state.user?.role!==\'admin\')return;\n const id=$(\'#memberId\').value,active=$(\'#memberActive\').checked;\n if(id&&!active&&!confirm(\'Konto deaktivieren? Bestehende Anmeldungen werden beendet.\'))return;\n const payload={display_name:$(\'#memberName\').value,email:$(\'#memberEmail\').value,role:$(\'#memberRole\').value,password:$(\'#memberPassword\').value,active};\n memberBusy=true;$(\'#memberSave\').disabled=true;\n try{await api(id?\'/api/members/\'+id:\'/api/members\',{method:id?\'PUT\':\'POST\',body:JSON.stringify(payload)});$(\'#memberForm\').reset();$(\'#memberForm\').classList.add(\'hidden\');await loadMembers();toast(id?\'Mitglied gespeichert\':\'Mitglied angelegt\')}catch(err){toast(err.message)}finally{memberBusy=false;$(\'#memberSave\').disabled=false}\n});\n\nconst isReader=()=>[\'commander\',\'treasurer\'].includes(state.user?.role);\nlet readerRows=[], readerSponsors=[], readerToken=0;\nfunction readerTab(sponsors){\n $(\'#readerYearsPanel\').classList.toggle(\'hidden\',sponsors);$(\'#readerSponsorsPanel\').classList.toggle(\'hidden\',!sponsors);\n $(\'#readerYearsTab\').className=sponsors?\'secondary\':\'primary\';$(\'#readerSponsorsTab\').className=sponsors?\'primary\':\'secondary\';\n if(sponsors)loadReaderSponsors();\n}\nasync function showReader(){\n $(\'#appView\').classList.add(\'hidden\');$(\'#loginView\').classList.add(\'hidden\');$(\'#readerView\').classList.remove(\'hidden\');\n $(\'#readerName\').textContent=state.user.display_name+\' · \'+memberRoleLabel(state.user.role)+\' · Nur Lesen\';\n readerTab(false);$(\'#readerYearsStatus\').textContent=\'Jahresdaten werden geladen …\';\n try{\n  const d=await api(\'/api/readonly/years\');readerRows=d.years||[];\n  const yrs=readerRows.slice().reverse();$(\'#readerYear\').innerHTML=yrs.map(r=>\'<option value="\'+r.year+\'">\'+r.year+\'</option>\').join(\'\');\n  const chosen=yrs.find(r=>r.has_sponsoring_data);if(chosen)$(\'#readerYear\').value=chosen.year;\n  const max=Math.max(1,...readerRows.map(r=>Number(r.sponsoring)+Number(r.donations)));\n  $(\'#readerYearsContent\').innerHTML=\'<div class="comparison-legend"><span><i style="background:#a71d2a"></i>Sponsoring</span><span><i style="background:#607eaa"></i>Geldspenden</span></div>\'+yrs.map(r=>{\n   const total=Number(r.sponsoring)+Number(r.donations);const label=r.has_sponsoring_data?euro(total):r.no_fest?r.event_note:\'Keine Daten verfügbar\';\n   return \'<div class="reader-year-row"><div class="reader-year-header"><b>\'+r.year+\'</b><b>\'+esc(label)+\'</b></div>\'+\n    (r.has_sponsoring_data?\'<div class="reader-bar"><span style="width:\'+Math.max(0,Number(r.sponsoring)/max*100)+\'%"></span><span style="width:\'+Math.max(0,Number(r.donations)/max*100)+\'%"></span></div><div class="reader-year-amounts"><span>Sponsoring: \'+esc(euro(r.sponsoring))+\'</span><span>Spenden: \'+esc(euro(r.donations))+\'</span><span>Offen: \'+esc(euro(r.sponsoring_open))+\'</span><span>Naturalvergütung: \'+esc(euro(r.natural_value))+\'</span><span>\'+Number(r.sponsors)+\' bestätigte Sponsoren</span></div>\':\'\')+\n    (r.has_sponsoring_data?\'<button class="secondary" style="margin-top:8px" type="button" data-reader-year="\'+r.year+\'">Sponsoren anzeigen</button>\':\'\')+\'</div>\';\n  }).join(\'\');\n  $(\'#readerYearsStatus\').textContent=\'\';\n }catch(e){$(\'#readerYearsStatus\').textContent=e.message}\n}\nasync function loadReaderSponsors(){\n const year=$(\'#readerYear\').value;if(!year)return;const t=++readerToken;\n readerSponsors=[];$(\'#readerSponsorsContent\').replaceChildren();$(\'#readerSponsorsStatus\').textContent=\'Sponsoren werden geladen …\';\n try{const d=await api(\'/api/readonly/sponsors?year=\'+encodeURIComponent(year));if(t!==readerToken)return;readerSponsors=d.sponsors||[];renderReaderSponsors()}\n catch(e){if(t===readerToken)$(\'#readerSponsorsStatus\').textContent=e.message}\n}\nfunction renderReaderSponsors(){\n const q=$(\'#readerSearch\').value.trim().toLocaleLowerCase(\'de\');\n const rows=readerSponsors.filter(s=>(s.company+\' \'+s.package).toLocaleLowerCase(\'de\').includes(q));\n $(\'#readerSponsorsStatus\').textContent=rows.length?rows.length+\' Sponsoren\':\'Keine Sponsoren gefunden.\';\n $(\'#readerSponsorsContent\').innerHTML=rows.map(s=>\'<article class="reader-sponsor"><h3>\'+esc(s.company)+\'</h3><span class="muted">\'+esc(s.package)+\'</span><div class="reader-year-amounts"><span>Vereinbarter Geldbetrag<b>\'+esc(euro(s.amount))+\'</b></span><span>Bezahlt<b>\'+esc(euro(s.received))+\'</b></span>\'+(s.natural_value>0?\'<span>Naturalvergütung<b>\'+esc(euro(s.natural_value))+\'</b></span>\':\'\')+\'</div></article>\').join(\'\');\n}\n$(\'#readerYearsTab\').onclick=()=>readerTab(false);\n$(\'#readerSponsorsTab\').onclick=()=>readerTab(true);\n$(\'#readerYear\').onchange=loadReaderSponsors;\n$(\'#readerSearch\').oninput=renderReaderSponsors;\n$(\'#readerYearsContent\').addEventListener(\'click\',e=>{const b=e.target.closest(\'[data-reader-year]\');if(b){$(\'#readerYear\').value=b.dataset.readerYear;readerTab(true)}});\n$(\'#readerLogout\').onclick=()=>$(\'#logoutBtn\').click();\n$(\'#readerPasswordForm\').addEventListener(\'submit\',async e=>{e.preventDefault();try{await api(\'/api/change-password\',{method:\'POST\',body:JSON.stringify({current_password:$(\'#readerOldPassword\').value,new_password:$(\'#readerNewPassword\').value})});e.target.reset();toast(\'Passwort geändert\')}catch(err){toast(err.message)}});\n\nboot();\n\n// Keep simple action buttons single-line while adapting text to their actual width.\n(() => {\n const measured=document.createElement(\'canvas\').getContext(\'2d\');\n function fit(b){\n   if(!b.isConnected||!b.clientWidth||!b.classList.contains(\'fit-label\'))return;\n   const cs=getComputedStyle(b), available=b.clientWidth-parseFloat(cs.paddingLeft)-parseFloat(cs.paddingRight);\n   if(available<=0)return;\n   const base=parseFloat(cs.getPropertyValue(\'--button-size\'))||16;\n   measured.font=cs.fontWeight+\' \'+base+\'px \'+cs.fontFamily;\n   const width=measured.measureText(b.textContent.trim()).width;\n   const size=Math.max(9,Math.min(base,Math.floor(base*available/Math.max(1,width)*10)/10));\n   if(b.style.getPropertyValue(\'--fitted-size\')!==size+\'px\') b.style.setProperty(\'--fitted-size\',size+\'px\');\n }\n const observer=typeof ResizeObserver===\'function\'?new ResizeObserver(entries=>entries.forEach(e=>fit(e.target))):null;\n const seen=new WeakSet();\n function scan(){\n   document.querySelectorAll(\'button\').forEach(b=>{\n     if(b.children.length||!b.textContent.trim()||b.matches(\'.icon-btn,.brand-home\'))return;\n     if(!b.classList.contains(\'fit-label\'))b.classList.add(\'fit-label\');if(!seen.has(b)){seen.add(b);observer?.observe(b)}\n     fit(b);\n   });\n }\n let scheduled=false;\n function queue(){if(!scheduled){scheduled=true;requestAnimationFrame(()=>{scheduled=false;scan()})}}\n new MutationObserver(queue).observe(document.body,{childList:true,subtree:true,characterData:true});\n window.addEventListener(\'resize\',queue);queue();\n})();\n\n// Year comparisons are read-only and use actual server-side receipts.\nlet comparisonRows=[],comparisonRequest=0;\nasync function loadYearComparison(){\n const requestId=++comparisonRequest;\n $(\'#comparisonStatus\').textContent=\'Jahresdaten werden geladen ...\';\n try{const response=await api(\'/api/reports/years\');if(requestId!==comparisonRequest)return;comparisonRows=response.years||[];renderYearComparison()}\n catch(e){if(requestId!==comparisonRequest)return;$(\'#comparisonStatus\').textContent=e.message;$(\'#comparisonContent\').innerHTML=\'\'}\n}\nfunction renderYearComparison(){\n const range=$(\'#compareRange\').value, scope=$(\'#compareScope\').value, latest=new Date().getFullYear();\n const source=comparisonRows.filter(r=>range===\'all\'||(r.year>=latest-Number(range)+1&&r.year<=latest));\n const rows=source.map(r=>({...r,shownData:scope===\'all\'?r.has_data:r.has_sponsoring_data,shownTotal:scope===\'all\'?r.total:Number(r.sponsoring)+Number(r.donations),shownOpen:scope===\'all\'?r.open:r.sponsoring_open}));\n const withData=rows.filter(r=>r.shownData), sums=key=>withData.reduce((sum,r)=>sum+Number(r[key]||0),0);\n const max=Math.max(1,...withData.map(r=>r.shownTotal));\n const categories=[[\'sponsoring\',\'Sponsoring\',\'sponsor\'],[\'donations\',\'Spenden\',\'donation\'],...(scope===\'all\'?[[\'incidents\',\'Einsatzverrechnung\',\'incident\']]:[])];\n const missingLabel=r=>r.no_fest?r.event_note:\'Keine Daten verfügbar\';\n const bar=(r,k,cls)=>\'<span class="comparison-bar \'+cls+\'" style="width:\'+Math.max(0,Math.min(100,Number(r[k]||0)/max*100))+\'%"></span>\';\n const moneyRow=(label,value)=>\'<div><span>\'+esc(label)+\'</span><b>\'+esc(euro(value))+\'</b></div>\';\n const detail=(r)=>{\n  const prior=comparisonRows.find(x=>x.year===r.year-1&&(scope===\'all\'?x.has_data:x.has_sponsoring_data)&&!x.no_fest);\n  const priorTotal=prior?(scope===\'all\'?prior.total:Number(prior.sponsoring)+Number(prior.donations)):0;\n  const delta=r.shownData&&!r.no_fest&&priorTotal>0?(r.shownTotal-priorTotal)/priorTotal*100:null;\n  const change=delta===null?\'\': \'<small class="comparison-change \'+(delta<0?\'negative\':\'positive\')+\'">\'+esc((delta>0?\'+\':\'\')+delta.toLocaleString(\'de-AT\',{maximumFractionDigits:1})+\' % zum Vorjahr\')+\'</small>\';\n  const archive=r.historical_pdf?\'<a class="archive-link" target="_blank" rel="noopener" href="/api/fest/\'+r.year+\'/historical-overview.pdf">Sponsoringübersicht (PDF)</a>\':\'\';\n  const event=r.no_fest?\'<small>\'+esc(r.event_note)+\'</small>\':r.fest_date?\'<small>Fest: \'+esc(sponsorDate(r.fest_date))+\'</small>\':\'\';\n  const amounts=r.shownData?\'<div class="year-values">\'+moneyRow(\'Sponsoring\',r.sponsoring)+moneyRow(\'Geldspenden\',r.donations)+(scope===\'all\'?moneyRow(\'Einsatzverrechnung\',r.incidents):\'\')+moneyRow(\'Offene Beträge\',r.shownOpen)+moneyRow(\'Naturalvergütungen (kein Geldeingang)\',r.natural_value)+\'<div><span>Bestätigte Sponsoren</span><b>\'+r.sponsors+\'</b></div><div><span>Absagen</span><b>\'+r.declined+\'</b></div></div>\':\'<p class="comparison-note muted">\'+esc(r.no_fest?\'Kein Feuerwehrfest in diesem Jahr.\':\'Für dieses Jahr wurden noch keine Finanzdaten erfasst.\')+\'</p>\';\n  return \'<details class="year-detail"><summary><span><b>\'+r.year+\'</b>\'+event+\'</span><span><b>\'+(r.shownData?esc(euro(r.shownTotal)):esc(missingLabel(r)))+\'</b>\'+change+\'</span></summary>\'+amounts+archive+\'<button type="button" class="secondary year-open" data-year-open="\'+r.year+\'">Jahr anzeigen</button></details>\';\n };\n const chartRow=r=>{const label=r.shownData?euro(r.shownTotal):missingLabel(r);return \'<div class="comparison-row\'+(!r.shownData?\' comparison-empty\':\'\')+\'"><div><b>\'+r.year+\'</b><b>\'+esc(label)+\'</b></div>\'+(r.shownData?\'<div class="comparison-track" aria-label="\'+esc(categories.map(([k,label])=>label+\': \'+euro(r[k])).join(\', \'))+\'">\'+categories.map(([k,label,cls])=>bar(r,k,cls)).join(\'\')+\'</div>\':\'<div class="comparison-track comparison-gap" aria-hidden="true"></div>\')+(r.shownData&&r.no_fest?\'<small class="muted">\'+esc(r.event_note)+\'</small>\':\'\')+\'</div>\'};\n $(\'#comparisonStatus\').textContent=withData.length?\'\':\'Noch keine Finanzdaten im gewählten Zeitraum.\';\n $(\'#comparisonContent\').innerHTML=\'<div class="comparison-summary"><div><span>Gesamte Geldeingänge</span><strong>\'+(withData.length?esc(euro(sums(\'shownTotal\'))):\'–\')+\'</strong></div><div><span>Offene Beträge</span><strong>\'+(withData.length?esc(euro(sums(\'shownOpen\'))):\'–\')+\'</strong></div></div>\'+\n \'<div class="comparison-legend">\'+categories.map(([k,label,cls])=>\'<span><i class="comparison-bar \'+cls+\'"></i>\'+esc(label)+\'</span>\').join(\'\')+\'</div>\'+\n \'<div class="comparison-chart" role="group" aria-label="Geldeingänge je Jahr">\'+rows.map(chartRow).join(\'\')+\'</div>\'+\n \'<h3>Jahresdetails</h3>\'+rows.slice().reverse().map(detail).join(\'\');\n}\n$(\'#compareRange\').onchange=renderYearComparison;\n$(\'#compareScope\').onchange=renderYearComparison;\n$(\'#comparisonContent\').addEventListener(\'click\',async e=>{const b=e.target.closest(\'[data-year-open]\');if(!b)return;await switchYear(Number(b.dataset.yearOpen));});\n'
MANIFEST_JSON = '{\n  "name": "FFNDF – Finanzmanagement",\n  "short_name": "FFNDF Finanzen",\n  "start_url": "/",\n  "display": "standalone",\n  "background_color": "#f5f1eb",\n  "theme_color": "#a71d2a",\n  "description": "Sponsoring, Spenden und Einsatzverrechnung der Feuerwehr Niederndorf"\n}'

STYLES_CSS += '\n/* FFNDf mobile fix 2.0.1 */\nhtml,body{width:100%;min-width:0;max-width:100%;overflow-x:hidden}\n.app{width:100%;grid-template-columns:250px minmax(0,1fr)}\n.main,.view,.topbar,.topbar>*,.card,.grid2,.settings-grid,.stats,.row2,.form-grid,.finance-hero,.hero-breakdown,.hero-breakdown>*,.finance-hero>*,.section-head>*,.recent-item>*{min-width:0;max-width:100%}\n.stats{grid-template-columns:repeat(4,minmax(0,1fr))}\n.card,.recent-item,.section-head,.finance-hero{overflow-wrap:anywhere}\n.table-wrap{width:100%;max-width:100%;min-width:0;overflow-x:auto;-webkit-overflow-scrolling:touch}\nlabel{min-width:0;max-width:100%}\ninput:not([type=checkbox]),textarea,select{min-width:0;max-width:100%}\n@media(min-width:981px){.grid2{grid-template-columns:minmax(0,1fr) minmax(0,1.15fr)}.settings-grid,.form-grid,.row2{grid-template-columns:repeat(2,minmax(0,1fr))}}\n@media(max-width:980px){\n.app,.grid2,.settings-grid{grid-template-columns:minmax(0,1fr)}\n.stats{grid-template-columns:repeat(2,minmax(0,1fr))}\n.mobile-nav{min-width:0;max-width:100%}\n.finance-hero>div:first-child{min-width:0}\n}\n@media(max-width:620px){\n.topbar{grid-template-columns:minmax(0,1fr);gap:12px}\n.topbar h1{font-size:clamp(22px,6vw,27px);overflow-wrap:anywhere}\n.top-actions{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));width:100%;gap:8px}\n.top-actions>*{width:100%;min-width:0!important;max-width:100%;white-space:normal!important;padding:10px 7px;min-height:44px}\n.mobile-nav{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:5px;overflow:visible}\n.mobile-nav .nav-btn{min-width:0;margin:0;padding:10px 4px;white-space:normal;text-align:center;overflow-wrap:anywhere;font-size:clamp(11px,3.2vw,14px)}\n.hero-breakdown{grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;width:100%}\n.hero-breakdown>div{padding:10px}\n.finance-hero{padding:16px;gap:12px}\n.stats{grid-template-columns:repeat(2,minmax(0,1fr))}\n.stat{padding:12px}\n.toolbar,.form-grid,.row2,.document-actions{grid-template-columns:minmax(0,1fr)}\n.toolbar input{min-width:0;width:100%}\ninput:not([type=checkbox]),textarea,select{width:100%;font-size:16px}\n.login-shell{padding:16px;grid-template-columns:minmax(0,1fr)}\n.login-card{padding:20px;min-width:0}\n.dialog-card{min-width:0;max-width:100%}\ndialog{max-width:100%;width:100%;overflow-x:hidden}\n.dialog-actions button{min-width:0;flex:1 1 125px}\n.status-row{grid-template-columns:minmax(0,1.2fr) minmax(0,1fr) 26px;gap:8px}\n.recent-item{min-width:0;grid-template-columns:38px minmax(0,1fr)}\n.task-row{grid-template-columns:minmax(0,1fr) auto}\n.toast{max-width:calc(100% - 36px);overflow-wrap:anywhere}\n}\n'

@app.get("/")
def index():
    return Response(INDEX_HTML, mimetype="text/html")

@app.get("/styles.css")
def styles_css():
    return Response(STYLES_CSS, mimetype="text/css")

@app.get("/app.js")
def app_js():
    return Response(APP_JS, mimetype="application/javascript")

@app.get("/manifest.json")
def manifest_json():
    return Response(MANIFEST_JSON, mimetype="application/manifest+json")


# Initialisation for the local Waitress service.
STYLES_CSS += '/* 2.3.8: compact invoice actions, email draft and update controls */\n.invoice-preview-toolbar{flex-wrap:wrap}\n.invoice-preview-heading{min-width:0;flex:1 1 140px}\n#invoiceMailOpen,#invoicePdfDownload{white-space:nowrap}\n#invoiceMailDialog{max-width:min(660px,100%);width:100%;max-height:92dvh;overflow:auto}\n#invoiceMailForm{min-width:0}\n#invoiceMailForm .form-grid{padding-bottom:12px}\n#mailBody,#smtpSignature{font-weight:400;line-height:1.45}\n.mail-attachment{background:var(--surface2);border:1px solid var(--line);border-radius:12px;padding:12px;overflow-wrap:anywhere}\n#updateJob{overflow-wrap:anywhere}\n#manualUpdate{margin-top:12px}\n#manualUpdate summary{cursor:pointer;font-weight:600}\n#mailSettingsCard{margin-top:12px}\n#mailSettingsCard form{margin-top:16px}\n@media(max-width:600px){.invoice-preview-toolbar{gap:6px;padding:10px}.invoice-preview-heading{flex:1 1 100%;order:-2;padding-right:44px}.invoice-preview-toolbar #closeInvoicePreview{position:absolute;top:8px;right:8px}.invoice-preview-toolbar #invoicePdfDownload,.invoice-preview-toolbar #invoiceMailOpen{flex:1;text-align:center;min-height:44px}.invoice-preview-toolbar{position:relative}#invoiceMailDialog{max-height:90dvh}#invoiceMailForm .form-grid{grid-template-columns:1fr}}\n'

STYLES_CSS += '\n/* 2.3.9: workflow stages and compact version accordions */\n.status-row.status-link{appearance:none;display:grid;grid-template-columns:minmax(0,1.3fr) minmax(0,1fr) 2ch;align-items:center;width:100%;margin:0;padding:10px 0;background:none;color:var(--text);border:0;border-radius:8px;font:inherit;text-align:left;gap:8px;cursor:pointer}\n.status-row.status-link:focus-visible{outline:2px solid var(--accent);outline-offset:3px}\n.status-row.status-link>span{overflow-wrap:anywhere;line-height:1.2;font-size:clamp(.85rem,3.8vw,1rem)}\n.status-row.status-link .bar{min-width:0}\n.status-row.status-link b{text-align:right}\n.tone-neutral{--stage:#697280;--stage-bg:#eef0f3}\n.tone-blue{--stage:#285c90;--stage-bg:#e6eff9}\n.tone-purple{--stage:#6a4691;--stage-bg:#eee8f5}\n.tone-orange{--stage:#975311;--stage-bg:#fff0dd}\n.tone-yellow{--stage:#715307;--stage-bg:#fff3cb}\n.tone-ok{--stage:#2e6b4f;--stage-bg:#e2f0e9}\n.tone-done{--stage:#23623d;--stage-bg:#d7efdf}\n.tone-danger{--stage:#a71d2a;--stage-bg:#f9e3e5}\n.status-row.status-link .bar i{background:var(--stage)}\n.badge.sponsor-stage{background:var(--stage-bg);color:var(--stage);white-space:normal;max-width:100%;overflow-wrap:anywhere}\n.badge.overdue{background:#f9e3e5;color:#a71d2a;font-weight:700}\n.update-history-entry{padding:0!important;border-top:1px solid var(--line);margin:0}\n.update-history-entry summary{display:flex;align-items:center;gap:8px;min-height:48px;padding:12px 0;cursor:pointer;list-style:none}\n.update-history-entry summary::-webkit-details-marker{display:none}\n.release-heading{display:flex;flex:1;flex-wrap:wrap;align-items:baseline;gap:4px 10px;min-width:0}\n.update-history-entry summary small{color:var(--muted);white-space:nowrap;margin:0}\n.update-history-entry summary .badge{white-space:nowrap;margin:0}\n.history-chevron{width:9px;height:9px;flex:none;border-right:2px solid var(--muted);border-bottom:2px solid var(--muted);transform:rotate(45deg);margin:0 6px 4px 4px}\n.update-history-entry[open] .history-chevron{transform:rotate(225deg);margin-bottom:0}\n.update-history-entry ul{margin:0!important;padding:0 10px 14px 22px;overflow-wrap:anywhere}\n#pageSub{overflow-wrap:anywhere}\n@media(max-width:620px){.status-row.status-link{grid-template-columns:minmax(0,1.4fr) minmax(0,1fr) 2ch}.release-heading{gap:2px 6px}.update-history-entry summary{gap:6px}}\n'

STYLES_CSS += '\n/* 2.5.1 Finanzmanagement */\n.inc-line{margin:12px 0;min-width:0}.inc-line h3{overflow-wrap:anywhere}.inc-line .section-head{gap:8px}.inc-line textarea{max-width:100%}.inc-breakdown{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:3px 12px;padding:8px 0;border-bottom:1px solid #dfe3e8;align-items:start}.inc-breakdown small{grid-column:1;overflow-wrap:anywhere}.inc-breakdown strong{grid-column:2;grid-row:1/3;white-space:nowrap}.inc-report-row{display:flex;justify-content:space-between;gap:10px;padding:12px 0;border-bottom:1px solid #dfe3e8}.inc-report-row b{white-space:nowrap}.dialog-body{overflow-y:auto;min-height:0;padding:16px;display:grid;gap:14px}.inc-line input,.inc-line select,#tariffRates input{max-width:100%;min-width:0}.mobile-nav .nav-btn{min-width:0;white-space:normal;overflow-wrap:anywhere}.festival-package{min-width:0}#tariffRates{max-height:60vh;overflow-y:auto;display:grid;gap:8px;margin:12px 0}#tariffCard label{margin:8px 0}#incError,#incPaymentError,#tariffError{color:#a71d2a;white-space:pre-wrap}#incidentDialog .dialog-card{max-height:85dvh}#incidentDialog,#incidentPaymentDialog{max-width:100%;width:min(720px,100%)}#incidentDialog .dialog-head,#incidentPaymentDialog .dialog-head{flex-shrink:0}#incidentDialog .dialog-actions,#incidentPaymentDialog .dialog-actions{flex-shrink:0}\n'

STYLES_CSS += '\n#incidentDialog .dialog-card,#incidentPaymentDialog .dialog-card{display:flex;flex-direction:column;max-height:85dvh;padding:14px}#incidentDialog .dialog-body,#incidentPaymentDialog .dialog-body{flex:1;overflow:auto;overscroll-behavior:contain;padding:7px 2px 16px}#tariffCard summary{cursor:pointer}#incAddLine,#incCalc{width:100%}#incidentDialog .sponsor-panel{min-width:0}#incidentList .sponsor-expanded{display:grid;gap:10px}'
STYLES_CSS += '\n/* 2.5.2: mobile layout, no unintended horizontal scrolling, centred actions. */\nhtml,body{min-width:0;max-width:100%;overflow-x:clip;overscroll-behavior-x:none}\n.app,.main,.view,.card,.dialog-card,.dialog-body,.form-grid,.sponsor-panel{min-width:0;max-width:100%}\ndialog{box-sizing:border-box;max-width:100%;overflow-x:hidden;overscroll-behavior-x:none}\ndialog form,dialog .dialog-body,dialog .form-grid,dialog .form-grid>*{min-width:0;max-width:100%}\ndialog .dialog-body{width:100%;grid-template-columns:minmax(0,1fr);overflow-x:hidden;overflow-y:auto}\ndialog .dialog-body>*{min-width:0;max-width:100%}\nlabel,input:not([type=checkbox]),textarea,select{min-width:0;max-width:100%;box-sizing:border-box}\ninput[type=date]{min-inline-size:0;width:100%;-webkit-appearance:none;appearance:none}\nbutton.fit-label:not(.hidden){--button-size:16px;display:inline-flex;align-items:center;justify-content:center;text-align:center;white-space:nowrap!important;overflow-wrap:normal!important;word-break:normal;line-height:1.2;font-size:var(--fitted-size,var(--button-size));max-width:100%;min-width:0}\nbutton.fit-label.nav-btn{--button-size:14px;min-height:44px}\nbutton.fit-label.compact{--button-size:13px}\nbutton.fit-label.ghost{--button-size:14px}\n.section-head{gap:10px;flex-wrap:wrap}\n.section-head>div{flex:1 1 180px}\n.section-head>button{flex:0 0 auto;min-height:44px}\n.dialog-actions button.fit-label{min-height:44px}\n@media(max-width:980px){\n .mobile-nav{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:6px;overflow:visible}\n .mobile-nav .nav-btn{grid-column:span 2;width:100%;margin:0;padding:8px 3px;white-space:nowrap;overflow-wrap:normal;word-break:normal;min-height:44px;display:flex;align-items:center;justify-content:center;text-align:center;font-size:clamp(10px,3vw,14px)}\n .mobile-nav .nav-btn.fit-label,.mobile-nav .nav-btn.fit-label[data-view=festival]{--button-size:14px;font-size:var(--fitted-size,clamp(10px,3vw,14px))}\n .mobile-nav .nav-btn[data-view=incidents],.mobile-nav .nav-btn[data-view=reports]{grid-column:span 3}\n .mobile-nav .nav-btn.active{background:#f6e3e5;color:var(--accent);border-color:#ecc8cc}\n}\n@media(max-width:620px){\n .dialog-card,.dialog-body{width:100%;min-width:0;max-width:100%}\n .form-grid,.row2{grid-template-columns:minmax(0,1fr)}\n .form-grid>*,.row2>*{min-width:0;max-width:100%}\n .top-actions button.fit-label{white-space:nowrap!important}\n #incidentDialog .dialog-card,#incidentPaymentDialog .dialog-card{width:100%;max-width:100%;overflow:hidden}\n #incidentDialog .dialog-body,#incidentPaymentDialog .dialog-body{width:100%;min-width:0;max-width:100%;overflow-x:hidden;overflow-y:auto}\n #newIncident{padding-inline:12px;min-width:106px;flex:0 0 auto}\n .dialog-actions button.fit-label{flex:1 1 0;min-width:0}\n}\n'

STYLES_CSS += '\n/* 2.5.3 – compact incident cards and outlined navigation */\n.mobile-nav .nav-btn{border:1px solid var(--line);border-radius:11px}\n.mobile-nav .nav-btn.active{background:#f6e3e5;color:var(--accent);border-color:#ecc8cc}\n.sidebar .nav-btn{border:1px solid #4a525f}\n.sidebar .nav-btn.active{border-color:var(--accent)}\n.hero-breakdown{grid-template-columns:repeat(2,minmax(0,1fr))}\n.hero-breakdown>div:last-child{grid-column:span 2}\n#heroDraftCard{cursor:pointer;min-width:0}\n#heroDraftCard small{display:block;color:inherit;margin-top:3px}\n#heroDraftCard.has-drafts b,#heroDraftCard.has-drafts small{color:#ffbf78}\n#heroDraftCard:focus-visible{outline:2px solid #ffbf78;outline-offset:2px}\n.inc-line{padding:0!important;overflow:hidden}\n.inc-line-summary{cursor:pointer;display:grid;grid-template-columns:minmax(0,1fr) auto 12px;gap:8px;align-items:center;padding:13px 10px;list-style:none}\n.inc-line-summary::-webkit-details-marker{display:none}\n.inc-line-summary b{display:block;overflow-wrap:anywhere}\n.inc-line-meta{display:block;color:var(--muted);margin-top:4px}\n.inc-line-amount{white-space:nowrap;font-size:.9rem}\n.inc-line[open] .inc-line-summary .sponsor-chevron{transform:rotate(225deg)}\n.inc-line-content{padding:0 12px 12px;min-width:0}\n.inc-line-actions{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px}\n.inc-line-actions button{flex:none}\n'

STYLES_CSS += '\n.plan-card details>summary{cursor:pointer;font-weight:700;padding:12px 0}\n.plan-row{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:10px 0;border-bottom:1px solid var(--line);min-width:0}\n.plan-row>span:first-child{min-width:0;flex:1}\n.plan-row small{display:block;color:var(--muted);margin-top:3px}\n.plan-row button{flex:none}\n.plan-event,.plan-mail{margin:8px 0}\n#planMailDialog .dialog-card{max-width:100%;overflow-x:hidden}\n.plan-mail summary{cursor:pointer;min-width:0}\n.plan-mail summary small{display:block;overflow-wrap:anywhere}\n.plan-mail label,.plan-event label{min-width:0}\n#planMessage{color:var(--muted)}\n'
STYLES_CSS += '\n.comparison-gap{background:transparent;border:1px dashed var(--line);height:12px}.comparison-empty b:last-child{font-weight:500;color:var(--muted);text-align:right}.comparison-note{padding:0 12px}.comparison-row small{display:block;margin-top:4px}.comparison-heading label{flex:1 1 125px}.comparison-heading>div{flex:1 0 100%}\n'
STYLES_CSS += '\n.member-row{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 0;border-top:1px solid var(--line);min-width:0}.member-row>div{min-width:0;overflow-wrap:anywhere}.member-row small{display:block;color:var(--muted);margin-top:4px}.member-row button{flex-shrink:0;white-space:nowrap}.member-actions{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}.member-actions button{white-space:nowrap;display:flex;align-items:center;justify-content:center}#memberForm{padding-top:12px;border-top:1px solid var(--line)}\n'

init_db()

if __name__ == "__main__":
    init_db()
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "8081")))

