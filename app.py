#!/usr/bin/env python3
"""NexoPanel: localhost-only VLESS/REALITY manager. Python standard library only."""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import subprocess
import threading
import time
import uuid
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlsplit

APP_DIR = Path("/opt/nexopanel")
WEB_FILE = APP_DIR / "web" / "index.html"
CONFIG_FILE = Path("/etc/nexopanel/config.json")
XRAY_CONFIG_FILE = Path("/etc/nexopanel/xray.json")
DB_FILE = Path("/var/lib/nexopanel/nexo.db")
XRAY_BIN = Path("/usr/local/bin/xray")
MAX_USERS = 50
SESSION_SECONDS = 12 * 60 * 60
CONFIG: dict = {}
APPLY_LOCK = threading.RLock()
LOGIN_ATTEMPTS: dict[str, list[float]] = {}
LOGIN_LOCK = threading.Lock()


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso_now() -> str:
    return utcnow().isoformat(timespec="seconds")


def db_connect() -> sqlite3.Connection:
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_FILE, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    with db_connect() as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                uuid TEXT NOT NULL UNIQUE,
                sub_token TEXT NOT NULL UNIQUE,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                expires_at TEXT,
                limit_bytes INTEGER NOT NULL DEFAULT 0,
                upload_bytes INTEGER NOT NULL DEFAULT 0,
                download_bytes INTEGER NOT NULL DEFAULT 0,
                last_up INTEGER NOT NULL DEFAULT 0,
                last_down INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        db.commit()
    try:
        DB_FILE.chmod(0o600)
    except OSError:
        pass


def password_hash(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=64)
    return salt.hex() + "$" + digest.hex()


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split("$", 1)
        actual = hashlib.scrypt(
            password.encode(), salt=bytes.fromhex(salt_hex),
            n=2**14, r=8, p=1, dklen=64
        )
        return hmac.compare_digest(actual.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def save_json_atomic(path: Path, value: dict, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temp.chmod(mode)
    os.replace(temp, path)


def load_config() -> dict:
    global CONFIG
    if not CONFIG:
        CONFIG = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    return CONFIG


def user_is_expired(user: sqlite3.Row | dict) -> bool:
    expiry = user["expires_at"]
    if not expiry:
        return False
    try:
        return dt.datetime.fromisoformat(expiry) <= utcnow()
    except ValueError:
        return True


def user_is_usable(user: sqlite3.Row | dict) -> bool:
    used = int(user["upload_bytes"]) + int(user["download_bytes"])
    quota = int(user["limit_bytes"])
    return bool(user["enabled"]) and not user_is_expired(user) and (quota == 0 or used < quota)


def xray_clients() -> list[dict]:
    clients: list[dict] = []
    with db_connect() as db:
        for user in db.execute("SELECT * FROM users ORDER BY id"):
            if user_is_usable(user):
                clients.append({
                    "id": user["uuid"],
                    "email": f"nexo-user-{user['id']}",
                    "flow": "xtls-rprx-vision"
                })
    return clients


def build_xray_config() -> dict:
    cfg = load_config()
    return {
        "log": {"loglevel": "warning"},
        "stats": {},
        "api": {"tag": "api", "services": ["StatsService"]},
        "policy": {
            "levels": {
                "0": {"statsUserUplink": True, "statsUserDownlink": True}
            }
        },
        "inbounds": [
            {
                "tag": "vless-in",
                "listen": "::" if ":" in cfg["server_ip"] else "0.0.0.0",
                "port": int(cfg["vpn_port"]),
                "protocol": "vless",
                "settings": {
                    "clients": xray_clients(),
                    "decryption": "none"
                },
                "streamSettings": {
                    "network": "raw",
                    "security": "reality",
                    "realitySettings": {
                        "show": False,
                        "target": cfg["reality_dest"],
                        "xver": 0,
                        "serverNames": [""],
                        "privateKey": cfg["private_key"],
                        "shortIds": [cfg["short_id"]]
                    }
                },
                "sniffing": {
                    "enabled": True,
                    "destOverride": ["http", "tls", "quic"],
                    "routeOnly": True
                }
            },
            {
                "tag": "api",
                "listen": "127.0.0.1",
                "port": 10085,
                "protocol": "dokodemo-door",
                "settings": {"address": "127.0.0.1"}
            }
        ],
        "outbounds": [
            {"protocol": "freedom", "tag": "direct"},
            {"protocol": "freedom", "tag": "api"}
        ],
        "routing": {
            "rules": [
                {"type": "field", "inboundTag": ["api"], "outboundTag": "api"}
            ]
        }
    }


def write_xray_config(validate: bool = True) -> None:
    data = build_xray_config()
    save_json_atomic(XRAY_CONFIG_FILE, data, 0o640)
    if validate:
        result = subprocess.run(
            [str(XRAY_BIN), "run", "-test", "-config", str(XRAY_CONFIG_FILE)],
            capture_output=True, text=True, timeout=20
        )
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout or "Xray config test failed").strip())


def apply_xray_config() -> None:
    with APPLY_LOCK:
        previous = XRAY_CONFIG_FILE.read_bytes() if XRAY_CONFIG_FILE.exists() else None
        try:
            write_xray_config(validate=True)
            subprocess.run(
                ["systemctl", "restart", "xray-nexo.service"],
                check=True, capture_output=True, text=True, timeout=30
            )
        except Exception as exc:
            if previous is not None:
                XRAY_CONFIG_FILE.write_bytes(previous)
                try:
                    subprocess.run(
                        ["systemctl", "restart", "xray-nexo.service"],
                        capture_output=True, timeout=30
                    )
                except Exception:
                    pass
            raise RuntimeError(f"Could not apply Xray configuration: {exc}") from exc


def reality_uri(user: sqlite3.Row | dict) -> str:
    cfg = load_config()
    name = quote(str(user["name"]), safe="")
    public_key = quote(cfg["public_key"], safe="")
    short_id = quote(cfg["short_id"], safe="")
    raw_address = cfg["server_ip"]
    parsed_address = ipaddress.ip_address(raw_address)
    address = f"[{raw_address}]" if parsed_address.version == 6 else raw_address
    port = int(cfg["vpn_port"])
    # The server intentionally advertises no SNI. An IP serverName makes Xray omit SNI.
    query = (
        "type=tcp&encryption=none&security=reality"
        f"&pbk={public_key}&fp=chrome&sni={quote(cfg['client_server_name'], safe='')}"
        f"&sid={short_id}&spx=%2F&flow=xtls-rprx-vision"
    )
    return f"vless://{user['uuid']}@{address}:{port}?{query}#Nexo-{name}"


def serialize_user(user: sqlite3.Row | dict) -> dict:
    upload = int(user["upload_bytes"])
    download = int(user["download_bytes"])
    quota = int(user["limit_bytes"])
    total = upload + download
    return {
        "id": int(user["id"]),
        "name": user["name"],
        "enabled": bool(user["enabled"]),
        "expired": user_is_expired(user),
        "created_at": user["created_at"],
        "expires_at": user["expires_at"],
        "limit_bytes": quota,
        "upload_bytes": upload,
        "download_bytes": download,
        "used_bytes": total,
        "remaining_bytes": max(0, quota - total) if quota else None,
        "usage_percent": min(100, round(total * 100 / quota)) if quota else 0,
        "usable": user_is_usable(user)
    }


def query_xray_stats() -> dict[str, tuple[int, int]] | None:
    if not XRAY_BIN.exists():
        return None
    try:
        result = subprocess.run(
            [str(XRAY_BIN), "api", "statsquery", "--server=127.0.0.1:10085", "-pattern", "user>>>"],
            capture_output=True, text=True, timeout=8
        )
        if result.returncode:
            return None
        payload = json.loads(result.stdout)
        entries = payload.get("stat", payload.get("stats", []))
        values: dict[str, list[int]] = {}
        for item in entries:
            name = str(item.get("name", ""))
            parts = name.split(">>>")
            if len(parts) != 4 or parts[0] != "user" or parts[2] != "traffic":
                continue
            key = parts[1]
            values.setdefault(key, [0, 0])
            if parts[3] == "uplink":
                values[key][0] = int(item.get("value", 0))
            elif parts[3] == "downlink":
                values[key][1] = int(item.get("value", 0))
        return {key: (pair[0], pair[1]) for key, pair in values.items()}
    except (OSError, ValueError, subprocess.SubprocessError, TypeError):
        return None


def traffic_worker() -> None:
    while True:
        try:
            stats = query_xray_stats()
            if stats is None:
                time.sleep(30)
                continue
            changed = False
            with db_connect() as db:
                rows = db.execute("SELECT * FROM users").fetchall()
                for user in rows:
                    key = f"nexo-user-{user['id']}"
                    current_up, current_down = stats.get(key, (0, 0))
                    old_up = int(user["last_up"])
                    old_down = int(user["last_down"])
                    # Xray counters reset when the core is restarted; retain lifetime totals.
                    delta_up = current_up - old_up if current_up >= old_up else current_up
                    delta_down = current_down - old_down if current_down >= old_down else current_down
                    if delta_up or delta_down or current_up != old_up or current_down != old_down:
                        db.execute(
                            """UPDATE users SET upload_bytes=upload_bytes+?, download_bytes=download_bytes+?,
                               last_up=?, last_down=? WHERE id=?""",
                            (max(0, delta_up), max(0, delta_down), current_up, current_down, user["id"])
                        )
                        changed = True
                db.commit()

                rows = db.execute("SELECT * FROM users WHERE enabled=1").fetchall()
                for user in rows:
                    used = int(user["upload_bytes"]) + int(user["download_bytes"])
                    expired = user_is_expired(user)
                    over_quota = int(user["limit_bytes"]) > 0 and used >= int(user["limit_bytes"])
                    if expired or over_quota:
                        db.execute("UPDATE users SET enabled=0 WHERE id=?", (user["id"],))
                        changed = True
                db.commit()
            if changed:
                # A restart is required to apply client removal; this briefly reconnects active users.
                try:
                    apply_xray_config()
                except Exception:
                    pass
        except Exception:
            pass
        time.sleep(30)


def initialize(password: str, server_ip: str, private_key: str, public_key: str, short_id: str, reality_dest: str) -> None:
    if len(password) < 12:
        raise SystemExit("Admin password must contain at least 12 characters.")
    if not re.fullmatch(r"[0-9a-f]{16}", short_id):
        raise SystemExit("REALITY short ID must be 16 lowercase hex characters.")
    try:
        import ipaddress
        ipaddress.ip_address(server_ip)
    except ValueError as exc:
        raise SystemExit("Server IP must be a valid IPv4 or IPv6 address.") from exc

    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    cfg = {
        "name": "NexoPanel",
        "server_ip": server_ip,
        "vpn_port": 443,
        "panel_port": 8787,
        "private_key": private_key,
        "public_key": public_key,
        "short_id": short_id,
        "reality_dest": reality_dest,
        "client_server_name": "1.1.1.1",
        "password_hash": password_hash(password),
        "session_secret": secrets.token_hex(48)
    }
    save_json_atomic(CONFIG_FILE, cfg, 0o600)
    load_config()
    init_db()
    write_xray_config(validate=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "NexoPanel/0.1"
    sys_version = ""

    def log_message(self, fmt: str, *args) -> None:
        # Keep access logs free of credentials, subscription tokens and UUIDs.
        return

    def send_bytes(self, status: int, content: bytes, content_type: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        if extra:
            for key, value in extra.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(content)

    def json(self, status: int, value: dict, extra: dict | None = None) -> None:
        self.send_bytes(status, json.dumps(value, ensure_ascii=False).encode(), "application/json; charset=utf-8", extra)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length < 0 or length > 65536:
            raise ValueError("Request body is too large.")
        raw = self.rfile.read(length) if length else b"{}"
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON object expected.")
        return parsed

    def session_cookie(self) -> str | None:
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            return cookie["nexo_session"].value if "nexo_session" in cookie else None
        except Exception:
            return None

    def is_authenticated(self) -> bool:
        raw = self.session_cookie()
        if not raw:
            return False
        try:
            token, expiry, signature = raw.split(".", 2)
            payload = f"{token}.{expiry}"
            expected = hmac.new(load_config()["session_secret"].encode(), payload.encode(), hashlib.sha256).hexdigest()
            return int(expiry) > int(time.time()) and hmac.compare_digest(signature, expected)
        except (ValueError, KeyError):
            return False

    def require_auth(self) -> bool:
        if self.is_authenticated():
            return True
        self.json(401, {"error": "لطفاً دوباره وارد شوید."})
        return False

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/":
            try:
                body = WEB_FILE.read_bytes()
                self.send_bytes(200, body, "text/html; charset=utf-8")
            except OSError:
                self.json(500, {"error": "پنل وب پیدا نشد."})
            return
        if path.startswith("/sub/"):
            token = path.split("/", 2)[2]
            with db_connect() as db:
                user = db.execute("SELECT * FROM users WHERE sub_token=?", (token,)).fetchone()
            if not user or not user_is_usable(user):
                self.send_bytes(404, b"not found\n", "text/plain; charset=utf-8")
                return
            content = base64.b64encode((reality_uri(user) + "\n").encode())
            self.send_bytes(200, content, "text/plain; charset=utf-8")
            return
        if path == "/api/me":
            self.json(200, {"authenticated": self.is_authenticated(), "name": "NexoPanel"})
            return
        if path.startswith("/api/"):
            if not self.require_auth():
                return
            if path == "/api/dashboard":
                self.get_dashboard()
                return
            if path == "/api/users":
                with db_connect() as db:
                    users = [serialize_user(row) for row in db.execute("SELECT * FROM users ORDER BY id DESC")]
                self.json(200, {"users": users, "max_users": MAX_USERS})
                return
            match = re.fullmatch(r"/api/users/(\d+)/export", path)
            if match:
                self.get_export(int(match.group(1)))
                return
        self.json(404, {"error": "مسیر پیدا نشد."})

    def get_dashboard(self) -> None:
        with db_connect() as db:
            rows = db.execute("SELECT * FROM users").fetchall()
        total_used = sum(int(row["upload_bytes"]) + int(row["download_bytes"]) for row in rows)
        active = sum(1 for row in rows if user_is_usable(row))
        expired = sum(1 for row in rows if user_is_expired(row))
        near_expiry = 0
        soon = utcnow() + dt.timedelta(days=7)
        for row in rows:
            if row["expires_at"]:
                try:
                    expiry = dt.datetime.fromisoformat(row["expires_at"])
                    if utcnow() < expiry <= soon:
                        near_expiry += 1
                except ValueError:
                    pass
        self.json(200, {
            "total_users": len(rows),
            "active_users": active,
            "expired_users": expired,
            "near_expiry": near_expiry,
            "total_used_bytes": total_used,
            "max_users": MAX_USERS,
            "server_ip": load_config()["server_ip"],
            "vpn_port": load_config()["vpn_port"],
            "xray_version": self.xray_version()
        })

    def xray_version(self) -> str:
        try:
            out = subprocess.run([str(XRAY_BIN), "version"], capture_output=True, text=True, timeout=3)
            return (out.stdout.splitlines()[0] if out.stdout else "installed").strip()
        except Exception:
            return "unknown"

    def get_export(self, user_id: int) -> None:
        with db_connect() as db:
            user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not user:
            self.json(404, {"error": "کاربر پیدا نشد."})
            return
        uri = reality_uri(user)
        encoded = base64.b64encode((uri + "\n").encode()).decode()
        self.json(200, {"uri": uri, "subscription_base64": encoded, "name": user["name"]})

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        try:
            body = self.read_json()
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            self.json(400, {"error": "درخواست نامعتبر است."})
            return
        if path == "/api/login":
            self.login(body)
            return
        if path == "/api/logout":
            self.json(200, {"ok": True}, {"Set-Cookie": "nexo_session=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"})
            return
        if not self.require_auth():
            return
        if path == "/api/users":
            self.create_user(body)
            return
        match = re.fullmatch(r"/api/users/(\d+)/reset-usage", path)
        if match:
            self.reset_usage(int(match.group(1)))
            return
        self.json(404, {"error": "مسیر پیدا نشد."})

    def do_PATCH(self) -> None:
        if not self.require_auth():
            return
        match = re.fullmatch(r"/api/users/(\d+)", urlsplit(self.path).path)
        if not match:
            self.json(404, {"error": "مسیر پیدا نشد."})
            return
        try:
            body = self.read_json()
            self.update_user(int(match.group(1)), body)
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            self.json(400, {"error": "درخواست نامعتبر است."})

    def do_DELETE(self) -> None:
        if not self.require_auth():
            return
        match = re.fullmatch(r"/api/users/(\d+)", urlsplit(self.path).path)
        if not match:
            self.json(404, {"error": "مسیر پیدا نشد."})
            return
        user_id = int(match.group(1))
        with db_connect() as db:
            row = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
            if not row:
                self.json(404, {"error": "کاربر پیدا نشد."})
                return
            backup = dict(row)
            db.execute("DELETE FROM users WHERE id=?", (user_id,))
            db.commit()
        try:
            apply_xray_config()
            self.json(200, {"ok": True})
        except Exception as exc:
            with db_connect() as db:
                db.execute(
                    """INSERT OR REPLACE INTO users
                       (id,name,uuid,sub_token,enabled,created_at,expires_at,limit_bytes,
                        upload_bytes,download_bytes,last_up,last_down)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    tuple(backup[k] for k in (
                        "id","name","uuid","sub_token","enabled","created_at","expires_at",
                        "limit_bytes","upload_bytes","download_bytes","last_up","last_down"
                    ))
                )
                db.commit()
            self.json(500, {"error": str(exc)})

    def login(self, body: dict) -> None:
        ip = self.client_address[0]
        now = time.time()
        with LOGIN_LOCK:
            recent = [t for t in LOGIN_ATTEMPTS.get(ip, []) if now - t < 300]
            if len(recent) >= 8:
                self.json(429, {"error": "تعداد تلاش زیاد است؛ پنج دقیقه بعد دوباره امتحان کنید."})
                return
            LOGIN_ATTEMPTS[ip] = recent + [now]
        if not verify_password(str(body.get("password", "")), load_config()["password_hash"]):
            self.json(401, {"error": "رمز عبور نادرست است."})
            return
        with LOGIN_LOCK:
            LOGIN_ATTEMPTS.pop(ip, None)
        token = secrets.token_urlsafe(32)
        expiry = int(time.time()) + SESSION_SECONDS
        payload = f"{token}.{expiry}"
        signature = hmac.new(load_config()["session_secret"].encode(), payload.encode(), hashlib.sha256).hexdigest()
        cookie = f"nexo_session={payload}.{signature}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_SECONDS}"
        self.json(200, {"ok": True}, {"Set-Cookie": cookie})

    def reset_usage(self, user_id: int) -> None:
        stats = query_xray_stats()
        if stats is None:
            self.json(503, {"error": "آمار Xray فعلاً در دسترس نیست؛ کمی بعد دوباره تلاش کنید."})
            return
        current_up, current_down = stats.get(f"nexo-user-{user_id}", (0, 0))
        with db_connect() as db:
            user = db.execute("SELECT id FROM users WHERE id=?", (user_id,)).fetchone()
            if not user:
                self.json(404, {"error": "کاربر پیدا نشد."})
                return
            db.execute(
                """UPDATE users SET upload_bytes=0, download_bytes=0, last_up=?, last_down=? WHERE id=?""",
                (current_up, current_down, user_id)
            )
            db.commit()
        self.json(200, {"ok": True})

    def create_user(self, body: dict) -> None:
        name = str(body.get("name", "")).strip()
        if not name or len(name) > 48:
            self.json(400, {"error": "نام کاربر باید بین ۱ تا ۴۸ کاراکتر باشد."})
            return
        try:
            quota_gb = float(body.get("limit_gb") or 0)
            if quota_gb < 0 or quota_gb > 1000000:
                raise ValueError
            quota = int(quota_gb * 1024**3)
            expires = self.parse_expiry(body.get("expires_on"))
        except (ValueError, TypeError):
            self.json(400, {"error": "حجم یا تاریخ انقضا معتبر نیست."})
            return
        with db_connect() as db:
            count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            if count >= MAX_USERS:
                self.json(409, {"error": f"حداکثر {MAX_USERS} کاربر مجاز است."})
                return
            try:
                cur = db.execute(
                    """INSERT INTO users(name, uuid, sub_token, enabled, created_at, expires_at, limit_bytes)
                       VALUES(?,?,?,?,?,?,?)""",
                    (name, str(uuid.uuid4()), secrets.token_urlsafe(24), 1, iso_now(), expires, quota)
                )
                user_id = cur.lastrowid
                db.commit()
            except sqlite3.IntegrityError:
                self.json(409, {"error": "این نام کاربری قبلاً ثبت شده است."})
                return
        try:
            apply_xray_config()
        except Exception as exc:
            with db_connect() as db:
                db.execute("DELETE FROM users WHERE id=?", (user_id,))
                db.commit()
            self.json(500, {"error": str(exc)})
            return
        with db_connect() as db:
            user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        self.json(201, {"user": serialize_user(user)})

    def parse_expiry(self, value: object) -> str | None:
        text = str(value or "").strip()
        if not text:
            return None
        parsed = dt.date.fromisoformat(text)
        return dt.datetime.combine(parsed, dt.time(23, 59, 59), dt.timezone.utc).isoformat()

    def update_user(self, user_id: int, body: dict) -> None:
        with db_connect() as db:
            user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
            if not user:
                self.json(404, {"error": "کاربر پیدا نشد."})
                return
            backup = dict(user)
            name = str(body.get("name", user["name"])).strip()
            if not name or len(name) > 48:
                self.json(400, {"error": "نام کاربر نامعتبر است."})
                return
            try:
                quota_gb = float(body["limit_gb"]) if "limit_gb" in body else int(user["limit_bytes"]) / 1024**3
                if quota_gb < 0 or quota_gb > 1000000:
                    raise ValueError
                quota = int(quota_gb * 1024**3)
                expires = self.parse_expiry(body["expires_on"]) if "expires_on" in body else user["expires_at"]
            except (ValueError, TypeError):
                self.json(400, {"error": "حجم یا تاریخ انقضا معتبر نیست."})
                return
            enabled = int(bool(body["enabled"])) if "enabled" in body else int(user["enabled"])
            try:
                db.execute(
                    "UPDATE users SET name=?, limit_bytes=?, expires_at=?, enabled=? WHERE id=?",
                    (name, quota, expires, enabled, user_id)
                )
                db.commit()
            except sqlite3.IntegrityError:
                self.json(409, {"error": "این نام کاربری قبلاً ثبت شده است."})
                return
        try:
            apply_xray_config()
        except Exception as exc:
            with db_connect() as db:
                db.execute(
                    "UPDATE users SET name=?, limit_bytes=?, expires_at=?, enabled=? WHERE id=?",
                    (backup["name"], backup["limit_bytes"], backup["expires_at"], backup["enabled"], user_id)
                )
                db.commit()
            self.json(500, {"error": str(exc)})
            return
        with db_connect() as db:
            updated = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        self.json(200, {"user": serialize_user(updated)})


def main() -> None:
    parser = argparse.ArgumentParser(description="NexoPanel")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init")
    init.add_argument("--password-file", required=True)
    init.add_argument("--server-ip", required=True)
    init.add_argument("--private-key", required=True)
    init.add_argument("--public-key", required=True)
    init.add_argument("--short-id", required=True)
    init.add_argument("--reality-dest", default="1.1.1.1:443")
    sub.add_parser("serve")
    args = parser.parse_args()

    if args.command == "init":
        password_path = Path(args.password_file)
        password = password_path.read_text(encoding="utf-8").strip()
        password_path.unlink(missing_ok=True)
        initialize(password, args.server_ip, args.private_key, args.public_key, args.short_id, args.reality_dest)
        print("NexoPanel initialized.")
        return

    load_config()
    init_db()
    server = ThreadingHTTPServer(("127.0.0.1", int(load_config()["panel_port"])), Handler)
    threading.Thread(target=traffic_worker, daemon=True).start()
    print(f"NexoPanel listening on 127.0.0.1:{load_config()['panel_port']}")
    server.serve_forever()


if __name__ == "__main__":
    main()
