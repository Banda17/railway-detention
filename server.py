"""
High-Performance SQLite-Backed Web Server for Railway Detention Management System
Zero external dependencies (Python standard library http.server + sqlite3)
Provides REST API & Static File Server
"""

import http.server
import socketserver
import os
import sys
import json
import sqlite3
import urllib.parse
import shutil
import tempfile
import threading
import time
import uuid
import signal
from datetime import datetime

# Configure standard streams for UTF-8 compatibility on Windows
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

PORT = int(os.environ.get("PORT", 8080))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Auto-detect Persistent Storage (Cloud Run Volume, Docker Mount, or Local)
# Priority: PERSISTENT_DIR env var -> /mnt/data (standard Cloud Run volume mount) -> BASE_DIR
default_data_dir = "/mnt/data" if os.path.exists("/mnt/data") and os.path.isdir("/mnt/data") else BASE_DIR
DATA_DIR = os.environ.get("PERSISTENT_DIR", default_data_dir)
os.makedirs(DATA_DIR, exist_ok=True)

PERSISTENT_DB_PATH = os.environ.get("DB_PATH", os.path.join(DATA_DIR, "detention.db"))
LOG_DIR = os.environ.get("LOG_DIR", os.path.join(DATA_DIR, "logs"))
BACKUP_DIR = os.environ.get("BACKUP_DIR", os.path.join(DATA_DIR, "backups"))

os.makedirs(LOG_DIR, exist_ok=True)
os.makedirs(BACKUP_DIR, exist_ok=True)

IS_CLOUD_RUN = bool(os.environ.get("K_SERVICE"))
IS_EXTERNAL_STORAGE = os.path.abspath(DATA_DIR) != os.path.abspath(BASE_DIR)

def check_persistent_storage():
    """Return True when database resides on local disk or a mounted external volume."""
    if not IS_CLOUD_RUN:
        return True
    if IS_EXTERNAL_STORAGE:
        try:
            if os.path.ismount(DATA_DIR):
                return True
            if os.path.exists("/proc/mounts"):
                with open("/proc/mounts", "r", encoding="utf-8") as mf:
                    mounts = mf.read()
                if DATA_DIR in mounts:
                    return True
        except Exception:
            pass
    return False

HAS_PERSISTENT_STORAGE = check_persistent_storage()

# On Cloud Run with a GCS FUSE mount (/mnt/data), running SQLite WAL directly over FUSE causes
# locking/mmap stalls and dropped WAL commits. Keep the live SQLite file on fast local temp disk
# and flush atomic snapshots to PERSISTENT_DB_PATH + JSON backups on every mutation.
if IS_EXTERNAL_STORAGE:
    DB_PATH = os.path.join(tempfile.gettempdir(), "railway_detention_live.db")
else:
    DB_PATH = PERSISTENT_DB_PATH

DB_LOCK = threading.RLock()
LOG_LOCK = threading.Lock()
INSTANCE_ID = uuid.uuid4().hex[:10]

import logging
from logging.handlers import RotatingFileHandler

# Setup file logger (persists to logs/server.log)
log_formatter = logging.Formatter("[%(asctime)s] %(levelname)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
file_handler = RotatingFileHandler(
    os.path.join(LOG_DIR, "server.log"),
    maxBytes=2*1024*1024,  # 2 MB per file
    backupCount=5,
    encoding="utf-8"
)
file_handler.setFormatter(log_formatter)

console_handler = logging.StreamHandler(sys.stdout)
console_handler.setFormatter(log_formatter)

logger = logging.getLogger("detention")
logger.setLevel(logging.INFO)
logger.addHandler(file_handler)
logger.addHandler(console_handler)

DATA_VERSION = int(time.time() * 1000)
_ID_SEQ = 0

def bump_data_version():
    global DATA_VERSION
    with DB_LOCK:
        now_ms = int(time.time() * 1000)
        DATA_VERSION = max(DATA_VERSION + 1, now_ms)
        return DATA_VERSION

def next_record_id(prefix):
    global _ID_SEQ
    with DB_LOCK:
        _ID_SEQ = (_ID_SEQ + 1) % 1000
        return f"{prefix}-{int(time.time() * 1000)}-{_ID_SEQ:03d}"

ACTIVITY_LOG_FILE = os.path.join(LOG_DIR, "activity_log.txt")

def log_activity(action, table_name, record_id, details="", payload=None):
    """
    Dedicated human-readable activity log file: logs/activity_log.txt
    Records every single INSERT, UPDATE, DELETE, and SYSTEM action with timestamps and payload.
    """
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    payload_str = ""
    if payload and isinstance(payload, dict):
        clean_items = [f"{k}={v}" for k, v in payload.items() if v not in (None, "")]
        if clean_items:
            payload_str = f" | Fields: [{', '.join(clean_items)}]"
    
    line = f"[{ts}] [{action.upper():<6}] [{table_name}] ID={record_id}: {details}{payload_str}\n"
    try:
        with LOG_LOCK:
            with open(ACTIVITY_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception as e:
        print(f"Failed to write to activity log: {e}")
    
    # Also log to structured server log
    logger.info(f"{action.upper()} on {table_name} (ID: {record_id}) - {details}")

import socket

def get_local_ip():
    # Attempt 1: connect to public DNS without sending packets
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    # Attempt 2: hostname resolution
    try:
        hostname = socket.gethostname()
        ip = socket.gethostbyname(hostname)
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    return "127.0.0.1"

def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
    except Exception:
        try:
            conn.execute("PRAGMA journal_mode = DELETE;")
        except Exception:
            pass
    try:
        conn.execute("PRAGMA synchronous = NORMAL;")
    except Exception:
        pass
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.row_factory = sqlite3.Row
    return conn

def atomic_write_json(target_path, data):
    os.makedirs(os.path.dirname(target_path), exist_ok=True)
    tmp_path = f"{target_path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, target_path)

def persist_db_snapshot(conn):
    """Flush a consistent single-file SQLite snapshot to PERSISTENT_DB_PATH when using fast local live DB."""
    if os.path.abspath(DB_PATH) == os.path.abspath(PERSISTENT_DB_PATH):
        return
    try:
        if conn.in_transaction:
            conn.commit()
        os.makedirs(os.path.dirname(PERSISTENT_DB_PATH), exist_ok=True)
        local_snap = os.path.join(tempfile.gettempdir(), f"detention_snap_{os.getpid()}.db")
        if os.path.exists(local_snap):
            os.remove(local_snap)
        snap_conn = sqlite3.connect(local_snap, timeout=15.0)
        try:
            conn.backup(snap_conn)
        finally:
            snap_conn.close()
        remote_tmp = f"{PERSISTENT_DB_PATH}.tmp.{os.getpid()}"
        shutil.copyfile(local_snap, remote_tmp)
        os.replace(remote_tmp, PERSISTENT_DB_PATH)
        if os.path.exists(local_snap):
            os.remove(local_snap)
    except Exception as e:
        print(f"Warning: persistent DB snapshot failed: {e}")

def _table_has_user_delete(cursor, table_name):
    try:
        cursor.execute(
            "SELECT 1 FROM audit_log WHERE action IN ('DELETE', 'RESET_WIPE') AND table_name IN (?, 'ALL_TABLES') LIMIT 1;",
            (table_name,)
        )
        if cursor.fetchone() is not None:
            return True
        cursor.execute("SELECT 1 FROM deleted_records WHERE table_name = ? LIMIT 1;", (table_name,))
        return cursor.fetchone() is not None
    except Exception:
        return False

def _get_deleted_map(cursor):
    result = {"loading_detention": [], "unloading_detention": [], "terminals": []}
    try:
        cursor.execute("SELECT id, table_name FROM deleted_records;")
        for r in cursor.fetchall():
            tbl = r["table_name"]
            if tbl in result:
                result[tbl].append(r["id"])
    except Exception:
        pass
    return result

def _is_deleted_tombstone(cursor, table_name, rec_id):
    if not rec_id:
        return False
    cursor.execute("SELECT 1 FROM deleted_records WHERE id = ? AND table_name = ? LIMIT 1;", (rec_id, table_name))
    return cursor.fetchone() is not None

def _purge_deleted_rows(conn):
    cursor = conn.cursor()
    purged = 0
    for tbl in ("loading_detention", "unloading_detention", "terminals"):
        cursor.execute(f"DELETE FROM {tbl} WHERE id IN (SELECT id FROM deleted_records WHERE table_name = ?);", (tbl,))
        purged += cursor.rowcount
    conn.commit()
    return purged

def sync_backup(conn):
    with DB_LOCK:
        bump_data_version()
        try:
            os.makedirs(BACKUP_DIR, exist_ok=True)
            cursor = conn.cursor()

            cursor.execute("SELECT * FROM loading_detention ORDER BY CAST(s_no AS INTEGER) ASC;")
            loading_rows = [dict(r) for r in cursor.fetchall()]
            if len(loading_rows) > 0 or _table_has_user_delete(cursor, "loading_detention"):
                atomic_write_json(os.path.join(BACKUP_DIR, "loading_backup.json"), loading_rows)

            cursor.execute("SELECT * FROM unloading_detention ORDER BY CAST(s_no AS INTEGER) ASC;")
            unloading_rows = [dict(r) for r in cursor.fetchall()]
            if len(unloading_rows) > 0 or _table_has_user_delete(cursor, "unloading_detention"):
                atomic_write_json(os.path.join(BACKUP_DIR, "unloading_backup.json"), unloading_rows)

            cursor.execute("SELECT * FROM terminals ORDER BY s_no ASC;")
            terminals_rows = [dict(r) for r in cursor.fetchall()]
            if len(terminals_rows) > 0 or _table_has_user_delete(cursor, "terminals"):
                atomic_write_json(os.path.join(BACKUP_DIR, "terminals_backup.json"), terminals_rows)

            cursor.execute("SELECT id, table_name, deleted_at FROM deleted_records ORDER BY deleted_at ASC;")
            deleted_rows = [dict(r) for r in cursor.fetchall()]
            atomic_write_json(os.path.join(BACKUP_DIR, "deleted_backup.json"), deleted_rows)

            persist_db_snapshot(conn)
        except Exception as e:
            print(f"Warning: backup sync failed: {e}")

class DetentionAPIHandler(http.server.SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=BASE_DIR, **kwargs)

    def end_headers(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/" or path.endswith((".html", ".js", ".css")):
            self.send_header("Cache-Control", "no-cache, must-revalidate")
        super().end_headers()

    def log_message(self, format, *args):
        # Clean logging
        pass

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, PATCH, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Admin-Pin")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, PATCH, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Admin-Pin")
        self.end_headers()

    def _get_admin_pin(self, cursor):
        try:
            cursor.execute("SELECT value FROM app_settings WHERE key = 'admin_pin';")
            row = cursor.fetchone()
            if row and row["value"]:
                return str(row["value"])
        except Exception:
            pass
        return os.environ.get("ADMIN_PIN", "1234")

    def _is_admin_authorized(self, cursor):
        provided = self.headers.get("X-Admin-Pin", "")
        return bool(provided) and provided == self._get_admin_pin(cursor)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path.startswith("/api/"):
            self.handle_api_get(path, urllib.parse.parse_qs(parsed.query))
        else:
            # Fall back to serving static files
            super().do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self.read_json_body()

        if path.startswith("/api/"):
            self.handle_api_post(path, body)
        else:
            self.send_error(404, "Not Found")

    def do_PUT(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self.read_json_body()

        if path.startswith("/api/"):
            self.handle_api_put(path, body)
        else:
            self.send_error(404, "Not Found")

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path.startswith("/api/"):
            self.handle_api_delete(path)
        else:
            self.send_error(404, "Not Found")

    def read_json_body(self):
        content_length = int(self.headers.get("Content-Length", 0))
        if content_length > 0:
            raw = self.rfile.read(content_length).decode("utf-8")
            try:
                return json.loads(raw)
            except Exception:
                return {}
        return {}

    # -------------------------------------------------------------
    # API Router Handlers
    # -------------------------------------------------------------
    def handle_api_get(self, path, query):
        conn = get_db()
        cursor = conn.cursor()

        try:
            # Network Info for Mobile
            if path == "/api/network-info":
                ip = get_local_ip()
                host_hdr = self.headers.get("Host", f"localhost:{PORT}")
                proto = self.headers.get("X-Forwarded-Proto", "http")
                base_url = f"{proto}://{host_hdr}"
                is_cloud = not (host_hdr.startswith("localhost") or host_hdr.startswith("127.0.0.1") or host_hdr.startswith("192.168."))
                self.send_json({
                    "localIp": ip,
                    "desktopUrl": f"{base_url}/" if is_cloud else f"http://localhost:{PORT}",
                    "mobileUrl": f"{base_url}/mobile.html" if is_cloud else f"http://{ip}:{PORT}/mobile.html"
                })

            # Real-time Cross-Device Sync Status Check (Mobile & Desktop)
            elif path == "/api/sync-status":
                deleted_map = _get_deleted_map(cursor)
                self.send_json({
                    "version": DATA_VERSION,
                    "instanceId": INSTANCE_ID,
                    "persistentStorage": HAS_PERSISTENT_STORAGE,
                    "deletedIds": deleted_map,
                    "serverTime": datetime.now().isoformat()
                })

            elif path == "/api/deleted":
                cursor.execute("SELECT id, table_name as tableName, deleted_at as deletedAt FROM deleted_records ORDER BY deleted_at DESC;")
                self.send_json([dict(r) for r in cursor.fetchall()])

            # Stats & Info
            elif path == "/api/stats":
                cursor.execute("SELECT COUNT(*) FROM terminals;")
                tot_terms = cursor.fetchone()[0]
                cursor.execute("SELECT COUNT(*) FROM terminals WHERE is_active = 1;")
                act_terms = cursor.fetchone()[0]
                cursor.execute("SELECT COUNT(*) FROM loading_detention;")
                tot_load = cursor.fetchone()[0]
                cursor.execute("SELECT COUNT(*) FROM unloading_detention;")
                tot_unload = cursor.fetchone()[0]

                db_size = os.path.getsize(DB_PATH) if os.path.exists(DB_PATH) else 0

                self.send_json({
                    "status": "online",
                    "database": "SQLite 3",
                    "walMode": True,
                    "version": DATA_VERSION,
                    "instanceId": INSTANCE_ID,
                    "persistentStorage": HAS_PERSISTENT_STORAGE,
                    "isCloudRun": IS_CLOUD_RUN,
                    "dataDir": DATA_DIR,
                    "dbSizeKb": round(db_size / 1024, 2),
                    "terminalsTotal": tot_terms,
                    "terminalsActive": act_terms,
                    "loadingRecords": tot_load,
                    "unloadingRecords": tot_unload
                })

            # Terminals List
            elif path == "/api/terminals":
                cursor.execute("SELECT id, s_no as sNo, code, name, category, subcategory, serving_station as servingStation, is_active as active FROM terminals ORDER BY s_no ASC;")
                rows = [dict(r) for r in cursor.fetchall()]
                for r in rows: r["active"] = bool(r["active"])
                self.send_json(rows)

            # Loading Detention List
            elif path == "/api/loading":
                cursor.execute("""
                SELECT id, s_no as sNo, station, arrl_time as arrlTime, placement_time as placementTime,
                       release_time as releaseTime, out_loco_no as outLocoNo, loco_arrl_time as locoArrlTime,
                       crew_arrl_time as crewArrlTime, tmr_arrl_time as tmrArrlTime, ready_time as readyTime,
                       dept_time as deptTime, remarks
                FROM loading_detention ORDER BY CAST(s_no AS INTEGER) ASC;
                """)
                self.send_json([dict(r) for r in cursor.fetchall()])

            # Unloading Detention List
            elif path == "/api/unloading":
                cursor.execute("""
                SELECT id, s_no as sNo, station, arrl_time as arrlTime, placement_time as placementTime,
                       release_time as releaseTime, out_loco_no as outLocoNo, loco_arrl_time as locoArrlTime,
                       crew_arrl_time as crewArrlTime, tmr_arrl_time as tmrArrlTime, ready_time as readyTime,
                       dept_time as deptTime, remarks
                FROM unloading_detention ORDER BY CAST(s_no AS INTEGER) ASC;
                """)
                self.send_json([dict(r) for r in cursor.fetchall()])

            # Settings
            elif path == "/api/settings":
                cursor.execute("SELECT key, value FROM app_settings WHERE key != 'admin_pin';")
                settings = {r["key"]: r["value"] for r in cursor.fetchall()}
                self.send_json(settings)

            # Full System Backup / Export
            elif path == "/api/backup":
                cursor.execute("SELECT * FROM terminals ORDER BY s_no ASC;")
                term_rows = [dict(r) for r in cursor.fetchall()]
                cursor.execute("SELECT * FROM loading_detention ORDER BY CAST(s_no AS INTEGER) ASC;")
                load_rows = [dict(r) for r in cursor.fetchall()]
                cursor.execute("SELECT * FROM unloading_detention ORDER BY CAST(s_no AS INTEGER) ASC;")
                unload_rows = [dict(r) for r in cursor.fetchall()]
                cursor.execute("SELECT key, value FROM app_settings WHERE key != 'admin_pin';")
                settings_rows = {r["key"]: r["value"] for r in cursor.fetchall()}
                cursor.execute("SELECT id, table_name, deleted_at FROM deleted_records ORDER BY deleted_at ASC;")
                deleted_rows = [dict(r) for r in cursor.fetchall()]
                self.send_json({
                    "version": "1.0",
                    "exportedAt": datetime.now().isoformat(),
                    "terminals": term_rows,
                    "loading": load_rows,
                    "unloading": unload_rows,
                    "deleted": deleted_rows,
                    "settings": settings_rows
                })

            # Activity Log Viewer
            elif path == "/api/logs":
                lines = []
                if os.path.exists(ACTIVITY_LOG_FILE):
                    try:
                        with LOG_LOCK:
                            with open(ACTIVITY_LOG_FILE, "r", encoding="utf-8") as f:
                                all_lines = f.readlines()
                                lines = [l for l in all_lines if l.strip()][-200:]
                    except Exception as e:
                        lines = [f"Error reading activity log: {e}\n"]

                # Always enrich with SQLite audit_log entries so DB-persisted history is never lost
                try:
                    cursor.execute("SELECT id, action, table_name, record_id, details, created_at FROM audit_log ORDER BY id DESC LIMIT 200;")
                    rows = list(reversed([dict(r) for r in cursor.fetchall()]))
                    if rows:
                        db_lines = [f"[{r['created_at']}] [{r['action']:<6}] [{r['table_name']}] ID={r['record_id']}: {r.get('details','')}\n" for r in rows]
                        existing_set = set(l.strip() for l in lines)
                        for dbl in db_lines:
                            if dbl.strip() not in existing_set:
                                lines.append(dbl)
                                existing_set.add(dbl.strip())
                except Exception:
                    pass

                lines = lines[-200:]
                self.send_json({
                    "status": "ok",
                    "logFile": ACTIVITY_LOG_FILE,
                    "totalLines": len(lines),
                    "entries": lines
                })

            else:
                self.send_json({"error": "Unknown API endpoint"}, 404)

        finally:
            conn.close()

    def handle_api_post(self, path, body):
        with DB_LOCK:
            conn = get_db()
            cursor = conn.cursor()

            try:
                if path == "/api/admin/verify":
                    pin = str(body.get("pin", ""))
                    if pin == self._get_admin_pin(cursor):
                        self.send_json({"valid": True})
                    else:
                        self.send_json({"valid": False, "error": "Invalid Admin PIN"}, 403)

                elif path == "/api/admin/change-pin":
                    curr = str(body.get("currentPin", "")) or self.headers.get("X-Admin-Pin", "")
                    new_pin = str(body.get("newPin", "")).strip()
                    if curr != self._get_admin_pin(cursor):
                        self.send_json({"error": "Current Admin PIN is incorrect"}, 403)
                        return
                    if len(new_pin) < 4:
                        self.send_json({"error": "New Admin PIN must be at least 4 characters"}, 400)
                        return
                    cursor.execute("INSERT OR REPLACE INTO app_settings (key, value, updated_at) VALUES ('admin_pin', ?, CURRENT_TIMESTAMP);", (new_pin,))
                    conn.commit()
                    persist_db_snapshot(conn)
                    log_activity("ADMIN", "app_settings", "ADMIN_PIN", "Admin PIN updated")
                    self.send_json({"success": True})

                elif path == "/api/terminals":
                    new_id = body.get("id") or next_record_id("TERM")
                    if _is_deleted_tombstone(cursor, "terminals", new_id):
                        self.send_json({"error": "Terminal was deleted by Admin", "deleted": True}, 410)
                        return
                    cursor.execute("SELECT COALESCE(MAX(s_no), 0) + 1 FROM terminals;")
                    s_no = body.get("sNo") or cursor.fetchone()[0]

                    cursor.execute("""
                    INSERT INTO terminals (id, s_no, code, name, category, subcategory, serving_station, is_active)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                    """, (
                        new_id,
                        s_no,
                        str(body.get("code", "")).upper().strip(),
                        str(body.get("name", "")).upper().strip(),
                        body.get("category", "Goods Shed"),
                        body.get("subcategory", "GROUP I"),
                        str(body.get("servingStation", "")).upper().strip(),
                        1 if body.get("active", True) else 0
                    ))
                    details = f"Added terminal {body.get('code')} ({body.get('name')})"
                    cursor.execute("INSERT INTO audit_log (action, table_name, record_id, details) VALUES ('INSERT', 'terminals', ?, ?);",
                                   (new_id, details))
                    conn.commit()
                    sync_backup(conn)
                    log_activity("INSERT", "terminals", new_id, details, body)
                    self.send_json({"success": True, "id": new_id, "version": DATA_VERSION})

                elif path == "/api/loading":
                    station = str(body.get("station", "")).upper().strip()
                    if not station:
                        self.send_json({"error": "Station is required"}, 400)
                        return
                    new_id = body.get("id") or next_record_id("LD")
                    if _is_deleted_tombstone(cursor, "loading_detention", new_id):
                        self.send_json({"error": "Record was deleted by Admin", "deleted": True}, 410)
                        return
                    cursor.execute("""
                    INSERT INTO loading_detention (
                        id, s_no, station, arrl_time, placement_time, release_time,
                        out_loco_no, loco_arrl_time, crew_arrl_time, tmr_arrl_time,
                        ready_time, dept_time, remarks
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """, (
                        new_id,
                        str(body.get("sNo", "")),
                        station,
                        body.get("arrlTime", ""),
                        body.get("placementTime", ""),
                        body.get("releaseTime", ""),
                        body.get("outLocoNo", ""),
                        body.get("locoArrlTime", ""),
                        body.get("crewArrlTime", ""),
                        body.get("tmrArrlTime", ""),
                        body.get("readyTime", ""),
                        body.get("deptTime", ""),
                        body.get("remarks", "")
                    ))
                    details = f"Station={station} SNo={body.get('sNo')} Loco={body.get('outLocoNo')}"
                    cursor.execute("INSERT INTO audit_log (action, table_name, record_id, details) VALUES ('INSERT', 'loading_detention', ?, ?);",
                                   (new_id, details))
                    conn.commit()
                    sync_backup(conn)
                    log_activity("INSERT", "loading_detention", new_id, details, body)
                    self.send_json({"success": True, "id": new_id, "version": DATA_VERSION})

                elif path == "/api/unloading":
                    station = str(body.get("station", "")).upper().strip()
                    if not station:
                        self.send_json({"error": "Station is required"}, 400)
                        return
                    new_id = body.get("id") or next_record_id("UD")
                    if _is_deleted_tombstone(cursor, "unloading_detention", new_id):
                        self.send_json({"error": "Record was deleted by Admin", "deleted": True}, 410)
                        return
                    cursor.execute("""
                    INSERT INTO unloading_detention (
                        id, s_no, station, arrl_time, placement_time, release_time,
                        out_loco_no, loco_arrl_time, crew_arrl_time, tmr_arrl_time,
                        ready_time, dept_time, remarks
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """, (
                        new_id,
                        str(body.get("sNo", "")),
                        station,
                        body.get("arrlTime", ""),
                        body.get("placementTime", ""),
                        body.get("releaseTime", ""),
                        body.get("outLocoNo", ""),
                        body.get("locoArrlTime", ""),
                        body.get("crewArrlTime", ""),
                        body.get("tmrArrlTime", ""),
                        body.get("readyTime", ""),
                        body.get("deptTime", ""),
                        body.get("remarks", "")
                    ))
                    details = f"Station={station} SNo={body.get('sNo')} Loco={body.get('outLocoNo')}"
                    cursor.execute("INSERT INTO audit_log (action, table_name, record_id, details) VALUES ('INSERT', 'unloading_detention', ?, ?);",
                                   (new_id, details))
                    conn.commit()
                    sync_backup(conn)
                    log_activity("INSERT", "unloading_detention", new_id, details, body)
                    self.send_json({"success": True, "id": new_id, "version": DATA_VERSION})

                elif path == "/api/settings":
                    for k, v in body.items():
                        if k == "admin_pin":
                            continue
                        cursor.execute("INSERT OR REPLACE INTO app_settings (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP);", (k, str(v)))
                    conn.commit()
                    bump_data_version()
                    persist_db_snapshot(conn)
                    log_activity("UPDATE", "app_settings", "SETTINGS", f"Updated settings: {[k for k in body.keys() if k != 'admin_pin']}", {k: v for k, v in body.items() if k != "admin_pin"})
                    self.send_json({"success": True, "version": DATA_VERSION})

                elif path == "/api/reset":
                    if not self._is_admin_authorized(cursor):
                        self.send_json({"error": "Admin Mode required to reset database"}, 403)
                        return
                    # STRICT SAFETY GUARD: Must send {"confirm": "CONFIRM RESET"}
                    if body.get("confirm") != "CONFIRM RESET":
                        logger.warning("RESET API rejected: missing {'confirm': 'CONFIRM RESET'}")
                        self.send_json({"error": "Reset blocked for safety. You must send {'confirm': 'CONFIRM RESET'}"}, 403)
                        return

                    logger.warning("RESET API called with confirmation! Creating safety backup first...")
                    sync_backup(conn)

                    cursor.execute("SELECT COUNT(*) FROM loading_detention;")
                    load_count = cursor.fetchone()[0]
                    cursor.execute("SELECT COUNT(*) FROM unloading_detention;")
                    unload_count = cursor.fetchone()[0]

                    if load_count > 0 or unload_count > 0:
                        os.makedirs(BACKUP_DIR, exist_ok=True)
                        ts = datetime.now().strftime("%Y%m%d_%H%M%S")

                        cursor.execute("SELECT * FROM loading_detention ORDER BY CAST(s_no AS INTEGER) ASC;")
                        load_rows = [dict(r) for r in cursor.fetchall()]
                        atomic_write_json(os.path.join(BACKUP_DIR, f"loading_BEFORE_RESET_{ts}.json"), load_rows)

                        cursor.execute("SELECT * FROM unloading_detention ORDER BY CAST(s_no AS INTEGER) ASC;")
                        unload_rows = [dict(r) for r in cursor.fetchall()]
                        atomic_write_json(os.path.join(BACKUP_DIR, f"unloading_BEFORE_RESET_{ts}.json"), unload_rows)

                        logger.warning(f"RESET: Backed up {load_count} loading + {unload_count} unloading records to backups/*_BEFORE_RESET_{ts}.json")

                    conn.close()
                    import init_db
                    init_db.DB_PATH = DB_PATH
                    init_db.initialize(force=True)
                    conn = get_db()
                    cursor = conn.cursor()
                    wipe_msg = f"Reset executed. Wiped {load_count} loading + {unload_count} unloading records."
                    cursor.execute("INSERT INTO audit_log (action, table_name, record_id, details) VALUES ('RESET_WIPE', 'ALL_TABLES', 'SYSTEM', ?);", (wipe_msg,))
                    conn.commit()
                    sync_backup(conn)
                    log_activity("RESET_WIPE", "ALL_TABLES", "SYSTEM", wipe_msg)
                    self.send_json({"success": True, "version": DATA_VERSION, "message": f"Database reset. {load_count + unload_count} records backed up to backups/ folder."})

                elif path == "/api/sync-cache":
                    # Resilient Cache Sync: Allows browser or mobile client to restore missing records
                    # while strictly honoring deleted_records tombstones so deleted items never reflect again!
                    cached_loading = body.get("loading", [])
                    cached_unloading = body.get("unloading", [])
                    deleted_tombstones = body.get("deletedTombstones", {})
                    restored_loading = 0
                    restored_unloading = 0
                    tombstones_applied = 0

                    if self._is_admin_authorized(cursor) and isinstance(deleted_tombstones, dict):
                        for tbl_name in ("loading_detention", "unloading_detention", "terminals"):
                            ids_list = deleted_tombstones.get(tbl_name, [])
                            if isinstance(ids_list, list):
                                for tid in ids_list:
                                    if tid:
                                        cursor.execute("INSERT OR IGNORE INTO deleted_records (id, table_name) VALUES (?, ?);", (str(tid), tbl_name))
                                        cursor.execute(f"DELETE FROM {tbl_name} WHERE id = ?;", (str(tid),))
                                        tombstones_applied += cursor.rowcount

                    if cached_loading and isinstance(cached_loading, list):
                        for item in cached_loading:
                            station = str(item.get("station", "")).upper().strip()
                            if not station:
                                continue
                            rid = item.get("id") or next_record_id("LD")
                            if _is_deleted_tombstone(cursor, "loading_detention", rid):
                                continue
                            cursor.execute("""
                            INSERT OR IGNORE INTO loading_detention (
                                id, s_no, station, arrl_time, placement_time, release_time,
                                out_loco_no, loco_arrl_time, crew_arrl_time, tmr_arrl_time,
                                ready_time, dept_time, remarks
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                            """, (
                                rid, str(item.get("sNo", "")), station,
                                item.get("arrlTime", ""), item.get("placementTime", ""), item.get("releaseTime", ""),
                                item.get("outLocoNo", ""), item.get("locoArrlTime", ""), item.get("crewArrlTime", ""),
                                item.get("tmrArrlTime", ""), item.get("readyTime", ""), item.get("deptTime", ""),
                                item.get("remarks", "")
                            ))
                            if cursor.rowcount > 0:
                                restored_loading += 1

                    if cached_unloading and isinstance(cached_unloading, list):
                        for item in cached_unloading:
                            station = str(item.get("station", "")).upper().strip()
                            if not station:
                                continue
                            rid = item.get("id") or next_record_id("UD")
                            if _is_deleted_tombstone(cursor, "unloading_detention", rid):
                                continue
                            cursor.execute("""
                            INSERT OR IGNORE INTO unloading_detention (
                                id, s_no, station, arrl_time, placement_time, release_time,
                                out_loco_no, loco_arrl_time, crew_arrl_time, tmr_arrl_time,
                                ready_time, dept_time, remarks
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                            """, (
                                rid, str(item.get("sNo", "")), station,
                                item.get("arrlTime", ""), item.get("placementTime", ""), item.get("releaseTime", ""),
                                item.get("outLocoNo", ""), item.get("locoArrlTime", ""), item.get("crewArrlTime", ""),
                                item.get("tmrArrlTime", ""), item.get("readyTime", ""), item.get("deptTime", ""),
                                item.get("remarks", "")
                            ))
                            if cursor.rowcount > 0:
                                restored_unloading += 1

                    if restored_loading > 0 or restored_unloading > 0 or tombstones_applied > 0:
                        msg = f"Cache sync: restored {restored_loading} loading, {restored_unloading} unloading; enforced {tombstones_applied} deletions."
                        cursor.execute("INSERT INTO audit_log (action, table_name, record_id, details) VALUES ('SYNC', 'CACHE_RESTORE', 'CLIENT', ?);", (msg,))
                        conn.commit()
                        sync_backup(conn)
                        log_activity("SYNC", "CACHE_RESTORE", "CLIENT", msg)

                    self.send_json({"success": True, "version": DATA_VERSION, "deletedIds": _get_deleted_map(cursor), "restoredLoading": restored_loading, "restoredUnloading": restored_unloading})

                elif path == "/api/bulk-delete":
                    if not self._is_admin_authorized(cursor):
                        self.send_json({"error": "Admin Mode required to bulk delete records"}, 403)
                        return

                    resource = body.get("resource", "")
                    ids = body.get("ids", [])
                    tbl_map = {
                        "terminals": "terminals",
                        "loading": "loading_detention",
                        "unloading": "unloading_detention"
                    }
                    if resource not in tbl_map:
                        self.send_json({"error": "Unknown resource"}, 400)
                        return
                    if not isinstance(ids, list) or len(ids) == 0:
                        self.send_json({"error": "No record IDs provided"}, 400)
                        return

                    tbl = tbl_map[resource]
                    clean_ids = [str(i).strip() for i in ids if i]
                    deleted_count = 0
                    for rec_id in clean_ids:
                        cursor.execute("INSERT OR IGNORE INTO deleted_records (id, table_name) VALUES (?, ?);", (rec_id, tbl))
                        cursor.execute(f"DELETE FROM {tbl} WHERE id = ?;", (rec_id,))
                        deleted_count += cursor.rowcount

                    details = f"ADMIN bulk permanently deleted {deleted_count} records ({len(clean_ids)} IDs) from {tbl}"
                    cursor.execute("INSERT INTO audit_log (action, table_name, record_id, details) VALUES ('DELETE', ?, ?, ?);",
                                   (tbl, f"BULK({len(clean_ids)})", details))
                    conn.commit()
                    sync_backup(conn)
                    log_activity("DELETE", tbl, f"BULK({len(clean_ids)})", details)
                    self.send_json({
                        "success": True,
                        "deletedCount": deleted_count,
                        "version": DATA_VERSION,
                        "deletedIds": _get_deleted_map(cursor)
                    })

                else:
                    self.send_json({"error": "Unknown POST endpoint"}, 404)

            finally:
                conn.close()

    def handle_api_put(self, path, body):
        with DB_LOCK:
            conn = get_db()
            cursor = conn.cursor()

            try:
                parts = path.strip("/").split("/")
                if len(parts) >= 3:
                    resource = parts[1]
                    rec_id = parts[2]

                    if resource == "terminals":
                        cursor.execute("""
                        UPDATE terminals
                        SET code = ?, name = ?, category = ?, subcategory = ?, serving_station = ?, is_active = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?;
                        """, (
                            str(body.get("code", "")).upper().strip(),
                            str(body.get("name", "")).upper().strip(),
                            body.get("category", "Goods Shed"),
                            body.get("subcategory", "GROUP I"),
                            str(body.get("servingStation", "")).upper().strip(),
                            1 if body.get("active", True) else 0,
                            rec_id
                        ))
                        if cursor.rowcount == 0:
                            self.send_json({"error": "Terminal not found"}, 404)
                            return
                        details = f"Updated terminal {body.get('code')}"
                        cursor.execute("INSERT INTO audit_log (action, table_name, record_id, details) VALUES ('UPDATE', 'terminals', ?, ?);",
                                       (rec_id, details))
                        conn.commit()
                        sync_backup(conn)
                        log_activity("UPDATE", "terminals", rec_id, details, body)
                        self.send_json({"success": True, "id": rec_id, "version": DATA_VERSION})

                    elif resource in ("loading", "unloading"):
                        tbl = "loading_detention" if resource == "loading" else "unloading_detention"
                        station = str(body.get("station", "")).upper().strip()
                        cursor.execute(f"""
                        UPDATE {tbl}
                        SET s_no = ?, station = ?, arrl_time = ?, placement_time = ?, release_time = ?,
                            out_loco_no = ?, loco_arrl_time = ?, crew_arrl_time = ?, tmr_arrl_time = ?,
                            ready_time = ?, dept_time = ?, remarks = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?;
                        """, (
                            str(body.get("sNo", "")),
                            station,
                            body.get("arrlTime", ""),
                            body.get("placementTime", ""),
                            body.get("releaseTime", ""),
                            body.get("outLocoNo", ""),
                            body.get("locoArrlTime", ""),
                            body.get("crewArrlTime", ""),
                            body.get("tmrArrlTime", ""),
                            body.get("readyTime", ""),
                            body.get("deptTime", ""),
                            body.get("remarks", ""),
                            rec_id
                        ))
                        if cursor.rowcount == 0:
                            self.send_json({"error": "Record not found"}, 404)
                            return
                        details = f"Updated record Station={station} SNo={body.get('sNo')}"
                        cursor.execute("INSERT INTO audit_log (action, table_name, record_id, details) VALUES ('UPDATE', ?, ?, ?);",
                                       (tbl, rec_id, details))
                        conn.commit()
                        sync_backup(conn)
                        log_activity("UPDATE", tbl, rec_id, details, body)
                        self.send_json({"success": True, "id": rec_id, "version": DATA_VERSION})

                    else:
                        self.send_json({"error": "Unknown resource"}, 404)
                else:
                    self.send_json({"error": "Invalid PUT path"}, 400)

            finally:
                conn.close()

    def handle_api_delete(self, path):
        with DB_LOCK:
            conn = get_db()
            cursor = conn.cursor()

            try:
                parts = path.strip("/").split("/")
                if len(parts) >= 3:
                    resource = parts[1]
                    rec_id = parts[2]

                    tbl_map = {
                        "terminals": "terminals",
                        "loading": "loading_detention",
                        "unloading": "unloading_detention"
                    }

                    if resource in tbl_map:
                        if not self._is_admin_authorized(cursor):
                            self.send_json({"error": "Admin Mode required to permanently delete records"}, 403)
                            return

                        tbl = tbl_map[resource]

                        cursor.execute(f"SELECT * FROM {tbl} WHERE id = ?;", (rec_id,))
                        row = cursor.fetchone()
                        snapshot = dict(row) if row else {}

                        cursor.execute("INSERT OR IGNORE INTO deleted_records (id, table_name) VALUES (?, ?);", (rec_id, tbl))
                        cursor.execute(f"DELETE FROM {tbl} WHERE id = ?;", (rec_id,))
                        if cursor.rowcount == 0 and not row:
                            conn.commit()
                            sync_backup(conn)
                            self.send_json({"success": True, "id": rec_id, "alreadyDeleted": True, "version": DATA_VERSION, "deletedIds": _get_deleted_map(cursor)})
                            return
                        details = f"ADMIN permanently deleted record snapshot: {snapshot}"
                        cursor.execute("INSERT INTO audit_log (action, table_name, record_id, details) VALUES ('DELETE', ?, ?, ?);",
                                       (tbl, rec_id, details))
                        conn.commit()
                        sync_backup(conn)
                        log_activity("DELETE", tbl, rec_id, details, snapshot)
                        self.send_json({"success": True, "id": rec_id, "version": DATA_VERSION, "deletedIds": _get_deleted_map(cursor)})
                    else:
                        self.send_json({"error": "Unknown resource"}, 404)
                else:
                    self.send_json({"error": "Invalid DELETE path"}, 400)

            finally:
                conn.close()

def free_port(port=8080):
    import subprocess
    try:
        # Check if port is already in use by another process
        output = subprocess.check_output(f'netstat -ano | findstr ":{port}" | findstr "LISTENING"', shell=True).decode()
        for line in output.strip().splitlines():
            parts = line.strip().split()
            if len(parts) >= 5:
                pid = parts[-1]
                if int(pid) != os.getpid():
                    print(f"Port {port} busy (PID {pid}). Reclaiming port...")
                    subprocess.call(f"taskkill /F /PID {pid}", shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    import time
                    time.sleep(1)
    except Exception:
        pass

def _is_valid_sqlite(path):
    if not os.path.exists(path) or os.path.getsize(path) < 4096:
        return False
    try:
        chk = sqlite3.connect(path, timeout=10.0)
        try:
            res = chk.execute("PRAGMA integrity_check;").fetchone()
            has_tbl = chk.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='loading_detention';"
            ).fetchone()[0]
            return bool(res and res[0] == "ok" and has_tbl > 0)
        finally:
            chk.close()
    except Exception:
        return False

def prepare_database():
    """Restore/initialize fast live SQLite database without overwriting user deletions."""
    if IS_EXTERNAL_STORAGE:
        for suffix in ("", "-wal", "-shm"):
            p = DB_PATH + suffix
            if os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass

        base_db = os.path.join(BASE_DIR, "detention.db")
        if _is_valid_sqlite(PERSISTENT_DB_PATH):
            shutil.copy2(PERSISTENT_DB_PATH, DB_PATH)
            print(f"[STORAGE] Loaded persistent database from {PERSISTENT_DB_PATH} -> {DB_PATH}")
        elif os.path.exists(base_db):
            shutil.copy2(base_db, DB_PATH)
            print(f"[STORAGE] Seeded baseline database from {base_db} -> {DB_PATH}")

        for bk_name in ("loading_backup.json", "unloading_backup.json", "terminals_backup.json"):
            src = os.path.join(BASE_DIR, "backups", bk_name)
            dst = os.path.join(BACKUP_DIR, bk_name)
            if os.path.exists(src) and not os.path.exists(dst):
                try:
                    shutil.copy2(src, dst)
                except Exception:
                    pass

    import init_db
    init_db.DB_PATH = DB_PATH
    db_existed = os.path.exists(DB_PATH)
    init_db.initialize(force=False, seed_demo=False, empty_terminals=False)
    if not db_existed:
        print("[INIT] Created fresh database with 53 terminals.")
    else:
        print("[INIT] Existing database verified. User data preserved.")

    # Auto-restore only if a table is empty AND was NOT intentionally emptied by user deletes/resets
    conn = get_db()
    try:
        c = conn.cursor()
        restored_any = False

        # Re-seed tombstones from deleted_backup.json if present and purge any stale rows
        del_bk_file = os.path.join(BACKUP_DIR, "deleted_backup.json")
        if os.path.exists(del_bk_file) and os.path.getsize(del_bk_file) > 2:
            try:
                with open(del_bk_file, "r", encoding="utf-8") as df:
                    del_items = json.load(df)
                for d in del_items:
                    if d.get("id") and d.get("table_name"):
                        c.execute("INSERT OR IGNORE INTO deleted_records (id, table_name) VALUES (?, ?);", (d["id"], d["table_name"]))
                conn.commit()
            except Exception as dex:
                print(f"[STORAGE WARNING] Could not load deleted_backup.json: {dex}")

        if _purge_deleted_rows(conn) > 0:
            restored_any = True

        c.execute("SELECT COUNT(*) FROM loading_detention;")
        load_count = c.fetchone()[0]
        if load_count == 0 and not _table_has_user_delete(c, "loading_detention"):
            bk_file = os.path.join(BACKUP_DIR, "loading_backup.json")
            init_file = os.path.join(BASE_DIR, "loading_initial.json")
            source_file = None
            if os.path.exists(bk_file) and os.path.getsize(bk_file) > 10:
                source_file = bk_file
            elif os.path.exists(init_file) and os.path.getsize(init_file) > 10:
                source_file = init_file

            if source_file:
                print(f"[SAFETY RESTORE] loading_detention was empty. Auto-restoring from {os.path.basename(source_file)}...")
                try:
                    with open(source_file, "r", encoding="utf-8") as f:
                        items = json.load(f)
                    for idx, item in enumerate(items):
                        rid = item.get("id") or f"LD-{idx+1:02d}"
                        c.execute("""
                        INSERT OR IGNORE INTO loading_detention (
                            id, s_no, station, arrl_time, placement_time, release_time,
                            out_loco_no, loco_arrl_time, crew_arrl_time, tmr_arrl_time,
                            ready_time, dept_time, remarks
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """, (
                            rid, str(item.get("sNo", idx+1)), item.get("station", "").upper().strip(),
                            item.get("arrlTime", ""), item.get("placementTime", ""), item.get("releaseTime", ""),
                            item.get("outLocoNo", ""), item.get("locoArrlTime", ""), item.get("crewArrlTime", ""),
                            item.get("tmrArrlTime", ""), item.get("readyTime", ""), item.get("deptTime", ""),
                            item.get("remarks", "")
                        ))
                    conn.commit()
                    _purge_deleted_rows(conn)
                    restored_any = True
                    log_activity("RESTORE", "loading_detention", "SYSTEM", f"Auto-restored {len(items)} records from {os.path.basename(source_file)}")
                    print(f"[SAFETY RESTORE] Successfully restored {len(items)} loading detention records.")
                except Exception as ex:
                    print(f"[SAFETY RESTORE WARNING] Could not auto-restore: {ex}")

        c.execute("SELECT COUNT(*) FROM unloading_detention;")
        unload_count = c.fetchone()[0]
        if unload_count == 0 and not _table_has_user_delete(c, "unloading_detention"):
            ubk_file = os.path.join(BACKUP_DIR, "unloading_backup.json")
            if os.path.exists(ubk_file) and os.path.getsize(ubk_file) > 10:
                try:
                    with open(ubk_file, "r", encoding="utf-8") as f:
                        uitems = json.load(f)
                    if uitems:
                        for idx, item in enumerate(uitems):
                            rid = item.get("id") or f"UD-{idx+1:02d}"
                            c.execute("""
                            INSERT OR IGNORE INTO unloading_detention (
                                id, s_no, station, arrl_time, placement_time, release_time,
                                out_loco_no, loco_arrl_time, crew_arrl_time, tmr_arrl_time,
                                ready_time, dept_time, remarks
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                            """, (
                                rid, str(item.get("sNo", idx+1)), item.get("station", "").upper().strip(),
                                item.get("arrlTime", ""), item.get("placementTime", ""), item.get("releaseTime", ""),
                                item.get("outLocoNo", ""), item.get("locoArrlTime", ""), item.get("crewArrlTime", ""),
                                item.get("tmrArrlTime", ""), item.get("readyTime", ""), item.get("deptTime", ""),
                                item.get("remarks", "")
                            ))
                        conn.commit()
                        restored_any = True
                        log_activity("RESTORE", "unloading_detention", "SYSTEM", f"Auto-restored {len(uitems)} records from unloading_backup.json")
                except Exception as ex:
                    print(f"[SAFETY RESTORE WARNING] Could not auto-restore unloading: {ex}")

        if restored_any or (IS_EXTERNAL_STORAGE and not os.path.exists(PERSISTENT_DB_PATH)):
            sync_backup(conn)
    finally:
        conn.close()

def run_server():
    os.chdir(BASE_DIR)
    if os.name == "nt":
        free_port(PORT)

    prepare_database()

    def _flush_on_shutdown(signum, frame):
        print(f"\n[SHUTDOWN] Signal {signum} received. Flushing snapshot...")
        try:
            with DB_LOCK:
                c = get_db()
                try:
                    persist_db_snapshot(c)
                finally:
                    c.close()
        except Exception as e:
            print(f"[SHUTDOWN WARNING] {e}")
        sys.exit(0)

    try:
        signal.signal(signal.SIGTERM, _flush_on_shutdown)
    except Exception:
        pass

    handler = DetentionAPIHandler
    local_ip = get_local_ip()
    try:
        with http.server.ThreadingHTTPServer(("", PORT), handler) as httpd:
            httpd.daemon_threads = True
            print("==================================================")
            print(" Railway Terminal Detention Management Server")
            print(f" Status: ONLINE (Port {PORT} | Multi-Threaded)")
            print("==================================================")
            print(f" [Desktop App] : http://localhost:{PORT}")
            print(f" [Mobile Phone]: http://{local_ip}:{PORT}/mobile.html")
            print(f" [Live DB]     : {DB_PATH}")
            print(f" [Persistent]  : {PERSISTENT_DB_PATH} (Mounted: {HAS_PERSISTENT_STORAGE})")
            print(" [Engine]      : SQLite3 WAL Mode Active")
            print("==================================================")
            print(" Ready for connections. Press Ctrl+C to stop.")
            try:
                httpd.serve_forever()
            except KeyboardInterrupt:
                print("\nShutting down server.")
    except OSError as e:
        print(f"\n[ERROR] Could not start server on port {PORT}: {e}")
        print("A process may already be using port 8080.")
        print("Please run 'stop.bat' or close any previous server windows, then try again.\n")
        if sys.stdin and sys.stdin.isatty():
            input("Press Enter to exit...")

if __name__ == "__main__":
    run_server()

