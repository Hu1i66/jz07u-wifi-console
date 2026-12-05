"""Private communication records and read-only modem collection."""

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
from contextlib import closing, contextmanager
from datetime import datetime, timezone


_CODE = re.compile(r"(?<![0-9])([0-9]{4,8})(?![0-9])")
_CODE_HINT = re.compile(r"验证码|校验码|verification\s+code|security\s+code|\botp\b", re.I)
_SEGMENT_WINDOW = 600


def verification_code(text):
    normalized = unicodedata.normalize("NFKC", text)
    candidates = set()
    for hint in _CODE_HINT.finditer(normalized):
        after = re.match(r"[\s:：是为您\[\]()【】=]{0,12}" + _CODE.pattern,
                         normalized[hint.end():])
        before = re.search(_CODE.pattern + r"[\s）)\]】为是的]{0,8}$",
                           normalized[max(0, hint.start() - 20):hint.start()])
        if after or before:
            candidates.add((after or before)[1])
    return next(iter(candidates)) if len(candidates) == 1 else None


def _now():
    return datetime.now(timezone.utc)


def _stamp(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Communication event time must include its timezone")
    return int(value.timestamp())


def _iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def _identity(*fields):
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode("utf-8")).hexdigest()


class CommunicationStore:
    def __init__(self, path):
        self.path = path
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(descriptor)
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sms (
                    id TEXT PRIMARY KEY, sim TEXT NOT NULL, sim_name TEXT NOT NULL,
                    sender TEXT NOT NULL, content TEXT NOT NULL, received INTEGER NOT NULL,
                    is_read INTEGER NOT NULL DEFAULT 0, notice_pending INTEGER NOT NULL DEFAULT 1
                );
                CREATE INDEX IF NOT EXISTS sms_recent ON sms(received DESC, id);
                CREATE TABLE IF NOT EXISTS sms_parts (
                    id TEXT PRIMARY KEY, sim TEXT NOT NULL, sender TEXT NOT NULL,
                    ref TEXT NOT NULL, total INTEGER NOT NULL, part INTEGER NOT NULL,
                    received INTEGER NOT NULL, content TEXT NOT NULL, assembled INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS sms_parts_lookup ON sms_parts(sim,sender,ref,total,received);
                CREATE TABLE IF NOT EXISTS calls (
                    id TEXT PRIMARY KEY, sim TEXT NOT NULL, sim_name TEXT NOT NULL,
                    modem_id TEXT NOT NULL, number TEXT, received INTEGER NOT NULL,
                    ended INTEGER, state TEXT NOT NULL, notice_pending INTEGER NOT NULL DEFAULT 1
                );
                CREATE INDEX IF NOT EXISTS calls_recent ON calls(received DESC, id);
                CREATE UNIQUE INDEX IF NOT EXISTS current_call ON calls(sim,modem_id) WHERE ended IS NULL;
            """)

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path, timeout=4)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def record_sms(self, sim, sim_name, records, *, sim_observed_since=None):
        if not records:
            return
        with self.connection() as db:
            for record in records:
                sender, content = record["sender"], record["text"]
                received = _stamp(record["received_at"])
                card, card_name = sim, sim_name
                if record.get("storage") == 1 and sim_observed_since is not None and received < sim_observed_since:
                    card, card_name = "unknown", "SIM 未确认"
                scope = card if card != "unknown" else "modem"
                key = _identity(scope, record.get("fingerprint") or (sender, content, received, record.get("segment")))
                segment = record.get("segment")
                if segment:
                    kind, ref, count, index = segment
                    reference = f"{kind}:{ref}"
                    inserted = db.execute("""INSERT OR IGNORE INTO sms_parts
                        (id,sim,sender,ref,total,part,received,content) VALUES (?,?,?,?,?,?,?,?)""",
                        (key, card, sender, reference, count, index, received, content))
                    if not inserted.rowcount:
                        continue
                    parts = {}
                    for part in db.execute("""
                         SELECT id, part, received, content FROM sms_parts
                         WHERE assembled=0 AND sim=? AND sender=? AND ref=? AND total=? AND received BETWEEN ? AND ?
                         ORDER BY abs(received - ?), id
                         """, (card, sender, reference, count, received - _SEGMENT_WINDOW, received + _SEGMENT_WINDOW, received)):
                        parts.setdefault(part["part"], part)
                    if len(parts) != count:
                        continue
                    ordered = [parts[i] for i in range(1, count + 1)]
                    db.executemany("UPDATE sms_parts SET assembled=1 WHERE id=?", ((p["id"],) for p in ordered))
                    key = _identity(*(part["id"] for part in ordered))
                    received = ordered[0]["received"]
                    content = "".join(part["content"] for part in ordered)
                db.execute("INSERT OR IGNORE INTO sms (id,sim,sim_name,sender,content,received) VALUES (?,?,?,?,?,?)",
                           (key, card, card_name, sender, content, received))

    def record_calls(self, sim, sim_name, samples, observed_at, *, continuous):
        """Merge call snapshots. Only a continuously observed ringing call can be marked missed."""
        at = _stamp(observed_at)
        with self.connection() as db:
            opened = db.execute("SELECT id, sim, modem_id, number, state FROM calls WHERE ended IS NULL").fetchall()
            current = {row["modem_id"]: row for row in opened if row["sim"] == sim}
            present = set()
            for call in samples:
                modem_id = str(call["call_id"])
                state = call["state"]
                number = call.get("number")
                row = current.get(modem_id)
                present.add(modem_id)
                if state == "ended":
                    if row:
                        self._end_call(db, row, at, continuous)
                    continue
                if row is None:
                    key = _identity(sim, modem_id, observed_at.isoformat())
                    db.execute("""INSERT INTO calls (id,sim,sim_name,modem_id,number,received,state)
                                  VALUES (?,?,?,?,?,?,?)""", (key, sim, sim_name, modem_id, number, at, state))
                else:
                    new_state = row["state"] if row["state"] == "answered" or state in {"disconnecting", "unknown"} else state
                    db.execute("UPDATE calls SET number=coalesce(?, number), state=? WHERE id=?",
                               (number, new_state, row["id"]))
            for row in opened:
                if row["sim"] != sim or row["modem_id"] not in present:
                    self._end_call(db, row, at, continuous and row["sim"] == sim)

    @staticmethod
    def _end_call(db, row, at, continuous):
        state = "answered" if row["state"] == "answered" else "missed" if continuous and row["state"] == "ringing" else "unknown"
        db.execute("UPDATE calls SET ended=?, state=? WHERE id=?", (at, state, row["id"]))

    @staticmethod
    def _public(row):
        values = dict(row)
        values["received_at"] = _iso(values.pop("received"))
        if values.get("ended") is not None:
            values["ended_at"] = _iso(values.pop("ended"))
        else:
            values.pop("ended", None)
        if "is_read" in values:
            values["is_read"] = bool(values["is_read"])
        return values

    def list_events(self, kind, query, page, limit):
        if kind == "sms":
            table, fields = "sms", "id,sim_name,sender,received,is_read"
            match = "(instr(lower(sender), lower(?)) OR instr(lower(content), lower(?)))"
            values = (query, query)
        elif kind == "call":
            table, fields = "calls", "id,sim_name,number,received,ended,state"
            match = "instr(coalesce(number,''), ?)"
            values = (query,)
        else:
            raise ValueError("Unsupported communication record type")
        where = " WHERE " + match if query else ""
        values = values if query else ()
        with self.connection() as db:
            count = db.execute(f"SELECT count(*) FROM {table}" + where, values).fetchone()[0]
            rows = db.execute(f"SELECT {fields} FROM {table}" + where + " ORDER BY received DESC,id LIMIT ? OFFSET ?",
                              (*values, limit, (page - 1) * limit))
            return {"items": [self._public(row) for row in rows], "total": count, "page": page, "limit": limit}

    def sms_detail(self, identity):
        with self.connection() as db:
            row = db.execute("SELECT id,sim_name,sender,received,content,is_read FROM sms WHERE id=?", (identity,)).fetchone()
            if row is None:
                return None
            return {**self._public(row), "verification_code": verification_code(row["content"])}

    def carrier_replies(self, sim, since):
        with self.connection() as db:
            rows = db.execute("""
                SELECT id, sender, received, content FROM sms
                WHERE sim=? AND received>=? AND sender IN ('10086', '+10086')
                ORDER BY received DESC, id LIMIT 20
                """, (sim, _stamp(since)))
            return [{"id": row["id"], "sender": "10086", "text": row["content"],
                     "received_at": datetime.fromtimestamp(row["received"], timezone.utc)}
                    for row in rows]

    def mark_read(self, identity):
        with self.connection() as db:
            changed = db.execute("UPDATE sms SET is_read=1 WHERE id=?", (identity,))
            return changed.rowcount == 1

    def pending_notices(self):
        with self.connection() as db:
            return [dict(row) for row in db.execute("""
                SELECT 'sms' AS kind,id,sim_name,received,NULL AS number FROM sms WHERE notice_pending=1
                UNION ALL
                SELECT 'call',id,sim_name,received,number FROM calls WHERE notice_pending=1
                ORDER BY received,id LIMIT 20
            """)]

    def notice_handed_off(self, kind, identity):
        with self.connection() as db:
            table = "sms" if kind == "sms" else "calls"
            db.execute(f"UPDATE {table} SET notice_pending=0 WHERE id=?", (identity,))
