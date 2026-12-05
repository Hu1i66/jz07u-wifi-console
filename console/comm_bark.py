"""Private Bark delivery queue for SIM communication events."""

import hashlib
import http.client
import json
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from cellular_traffic import save_json


KINDS = ("sms", "call")
BEIJING = timezone(timedelta(hours=8))
POLL_SECONDS = 5
RETRY_LIMIT = 900
CONNECTION_TIMEOUT = 6
RESPONSE_LIMIT = 16384


class BarkDeliveryError(Exception):
    """An error code safe to store and disclose through the management API."""


def _configuration(path):
    try:
        with path.open() as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                return "invalid", None
            raw = json.load(source)
        if not isinstance(raw, dict):
            return "invalid", None
        url, key = raw.get("server_url"), raw.get("device_key")
        if (not isinstance(url, str) or not re.fullmatch(r"[!-~]{1,2048}", url) or "\\" in url
                or not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,256}", key)):
            return "invalid", None
        base = urlsplit(url)
        port = base.port
        if (base.scheme != "https" or not base.hostname or base.username is not None
                or port == 0 or "?" in url or "#" in url):
            return "invalid", None
        if any(type(raw.get(kind + "_enabled", False)) is not bool for kind in KINDS):
            return "invalid", None
    except FileNotFoundError:
        return "not_configured", None
    except (OSError, ValueError):
        return "invalid", None
    return "configured", raw


def _push(server_url, device_key, payload):
    target = urlsplit(server_url)
    path = target.path.rstrip("/")
    if not path.endswith("/push"):
        path += "/push"
    connection = http.client.HTTPSConnection(target.hostname, port=target.port, timeout=CONNECTION_TIMEOUT)
    try:
        connection.request("POST", path, json.dumps({**payload, "device_key": device_key}).encode("utf-8"),
                           {"Content-Type": "application/json", "Connection": "close"})
        with connection.getresponse() as response:
            if response.status != 200:
                raise BarkDeliveryError(f"http_{response.status}")
            body = response.read(RESPONSE_LIMIT + 1)
            if len(body) > RESPONSE_LIMIT:
                raise BarkDeliveryError("invalid_response")
            result = json.loads(body)
            if not isinstance(result, dict) or result.get("code") != 200:
                raise BarkDeliveryError("not_accepted")
    except (OSError, http.client.HTTPException):
        raise BarkDeliveryError("unreachable") from None
    except ValueError:
        raise BarkDeliveryError("invalid_response") from None
    finally:
        connection.close()


def _timestamp(seen_at):
    if isinstance(seen_at, str):
        seen_at = datetime.fromisoformat(seen_at.replace("Z", "+00:00"))
    if not isinstance(seen_at, datetime) or seen_at.utcoffset() is None:
        raise ValueError("通知时间须包含时区")
    return seen_at.astimezone(BEIJING).isoformat(timespec="seconds")


def _payload(row):
    kind, sim, seen_at = row["kind"], row["sim_name"], row["seen_at"]
    when = datetime.fromisoformat(seen_at).strftime("%Y-%m-%d %H:%M:%S")
    if kind == "call":
        body = f"{row['number'] or '未知号码'} · {sim} · {when}"
        title = "JZ07U 来电"
    elif kind == "sms":
        body = f"{sim} · {when}"
        title = "JZ07U 收到短信"
    else:
        body = f"通信通知测试 · {when}"
        title = "JZ07U Bark 测试"
    return {"id": row["id"], "title": title, "body": body, "group": "JZ07U"}


class BarkNotifications:
    def __init__(self, queue_path, config_path, *, sender=_push, clock=time.time):
        self.queue_path = Path(queue_path)
        self.config_path = Path(config_path)
        self.sender = sender
        self.clock = clock
        self.config_lock = threading.Lock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.worker = None
        self.queue_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.queue_path, os.O_CREAT | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with closing(self._connect()) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS bark_queue (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, sim_name TEXT NOT NULL,
                    seen_at TEXT NOT NULL, number TEXT, created_at REAL NOT NULL,
                    state TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0,
                    next_at REAL NOT NULL, last_error TEXT
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS bark_due ON bark_queue(state, next_at)")

    def _connect(self):
        db = sqlite3.connect(self.queue_path, timeout=3)
        db.row_factory = sqlite3.Row
        return db

    def status(self):
        config_status, config = _configuration(self.config_path)
        config = config or {}
        with closing(self._connect()) as db:
            number, = db.execute("SELECT COUNT(*) FROM bark_queue WHERE state = 'pending' AND kind != 'test'").fetchone()
            last = db.execute("""
                SELECT id, state, seen_at, last_error FROM bark_queue
                WHERE kind = 'test' ORDER BY created_at DESC, rowid DESC LIMIT 1
            """).fetchone()
            return {"configured": config_status == "configured", "config_status": config_status,
                    "sms_enabled": config.get("sms_enabled", False), "call_enabled": config.get("call_enabled", False),
                    "pending": number, "last_test": dict(last) if last is not None else None}

    def set_enabled(self, kind, enabled):
        if kind not in KINDS or type(enabled) is not bool:
            return 400, {"error": "通知类型或开关无效。"}
        with self.config_lock:
            _, config = _configuration(self.config_path)
            if config is None:
                return 409, {"error": "请先配置 Bark。"}
            config[kind + "_enabled"] = enabled
            save_json(self.config_path, config)
        self.wake.set()
        return 200, self.status()

    def notify(self, event_id, kind, sim_name, seen_at, number=None):
        if kind not in KINDS or type(event_id) not in (str, int) or event_id == "":
            raise ValueError("通知事件无效")
        _, config = _configuration(self.config_path)
        if not config or not config.get(kind + "_enabled", False):
            return False
        notification_id = hashlib.sha256(f"{kind}:{event_id}".encode()).hexdigest()[:40]
        sim_name = " ".join(sim_name.split())[:80] if isinstance(sim_name, str) else ""
        if kind != "call" or not isinstance(number, str) or not re.fullmatch(r"\+?[0-9*# -]{1,32}", number):
            number = None
        stamp = _timestamp(seen_at)
        now = self.clock()
        with closing(self._connect()) as db, db:
            db.execute("""
                INSERT INTO bark_queue(id, kind, sim_name, seen_at, number, created_at, state, next_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?) ON CONFLICT(id) DO NOTHING
            """, (notification_id, kind, sim_name or "未知 SIM", stamp, number, now, now))
        self.wake.set()
        return True

    def test(self):
        _, config = _configuration(self.config_path)
        if config is None:
            return 409, {"error": "请先配置 Bark。"}
        now = self.clock()
        notification_id = uuid.uuid4().hex
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM bark_queue WHERE kind = 'test' AND state = 'pending' LIMIT 1").fetchone():
                return 409, {"error": "已有 Bark 测试正在进行。"}
            db.execute("""
                INSERT INTO bark_queue(id, kind, sim_name, seen_at, created_at, state, next_at)
                VALUES (?, 'test', '', ?, ?, 'pending', ?)
            """, (notification_id, _timestamp(datetime.fromtimestamp(now, BEIJING)), now, now))
        self.wake.set()
        return 202, {"id": notification_id, "state": "pending"}

    def _deliver_due(self):
        _, config = _configuration(self.config_path)
        if config is None:
            return False
        with closing(self._connect()) as db:
            message = db.execute("""
                SELECT * FROM bark_queue WHERE state = 'pending' AND next_at <= ? AND (
                    kind = 'test' OR (kind = 'sms' AND ?) OR (kind = 'call' AND ?)
                )
                ORDER BY (kind = 'test') DESC, next_at, rowid LIMIT 1
            """, (self.clock(), config.get("sms_enabled", False), config.get("call_enabled", False))).fetchone()
        if message is None:
            return False
        try:
            self.sender(config["server_url"], config["device_key"], _payload(message))
            state, error = "accepted", None
        except BarkDeliveryError as failure:
            raw = str(failure)
            error = raw if raw in {"unreachable", "invalid_response", "not_accepted"} or re.fullmatch(
                r"http_[1-5][0-9]{2}", raw) else "delivery_failed"
            state = "failed" if message["kind"] == "test" else "pending"
        delay = min(RETRY_LIMIT, 10 * (2 ** min(message["attempt"], 7)))
        with closing(self._connect()) as db, db:
            db.execute("""
                UPDATE bark_queue SET state = ?, last_error = ?, attempt = attempt + 1, next_at = ?
                WHERE id = ?
            """, (state, error, self.clock() + delay, message["id"]))
        return True

    def _run(self):
        while not self.stop.is_set():
            # Clear before processing so an enqueue during the network request still wakes the worker.
            self.wake.clear()
            try:
                if self._deliver_due():
                    continue
            except sqlite3.Error:
                # Retry after a transient disk error without logging private queue data.
                pass
            self.wake.wait(POLL_SECONDS)

    def start(self):
        if self.worker is None:
            self.worker = threading.Thread(target=self._run, daemon=True, name="sp970-bark")
            self.worker.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.worker is not None:
            self.worker.join(timeout=CONNECTION_TIMEOUT + 1)
