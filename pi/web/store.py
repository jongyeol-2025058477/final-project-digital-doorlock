"""SQLite storage shared by the HTTP and serial workers."""

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Condition

from pi.serial_link import LinkEvent, State


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def utc_text(value):
    return value.astimezone(timezone.utc).isoformat() if value is not None else None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS commands (
    web_id TEXT PRIMARY KEY, target TEXT NOT NULL, requested_at TEXT NOT NULL,
    rid TEXT UNIQUE, tx_frame TEXT, sent_frame TEXT, rx_frame TEXT, received_at TEXT,
    outcome TEXT NOT NULL, effect TEXT, result_state TEXT, error_reason TEXT,
    finished_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending ON commands(outcome)
    WHERE outcome = 'pending';
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, source TEXT NOT NULL,
    state TEXT, received_at TEXT, recorded_at TEXT NOT NULL, frame TEXT,
    web_id TEXT REFERENCES commands(web_id), rid TEXT, effect TEXT, reason TEXT,
    label TEXT, serial_status TEXT NOT NULL, current_state TEXT
);
CREATE INDEX IF NOT EXISTS history_seq ON events(seq) WHERE label IS NOT NULL;
"""

_COMMAND = """
SELECT web_id, target, outcome AS status, result_state AS state, effect, error_reason AS error
FROM commands WHERE web_id = ?
"""


class StorageUnavailable(Exception):
    """The event recorder has not finished recovering."""


class Store:
    def __init__(self, path):
        self.changed = Condition()
        self.storage_status = "ready"
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=0)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(_SCHEMA)

    @contextmanager
    def transaction(self, *, write=False):
        with self.changed, self.db:
            self.db.execute("BEGIN")
            yield
        if write:
            self.wake()

    def wake(self):
        with self.changed:
            self.changed.notify_all()

    def close(self):
        with self.changed:
            self.db.close()

    def mark_unavailable(self):
        with self.changed:
            if self.storage_status == "unavailable":
                return False
            self.storage_status = "unavailable"
            self.changed.notify_all()
            return True

    def restore_if_writable(self):
        with self.changed:
            if self.storage_status == "ready":
                return
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
            self.storage_status = "ready"
            self.changed.notify_all()

    def recover(self):
        with self.transaction(write=True):
            self.db.execute(
                """UPDATE commands SET outcome = 'unknown', finished_at = ?,
                   error_reason = 'web_restart' WHERE outcome = 'pending'""",
                (utc_now(),),
            )
            if self._current()["state"] is not None:
                self._append(LinkEvent("UNKNOWN", None, reason="web_restart"))

    def _command(self, web_id):
        row = self.db.execute(_COMMAND, (web_id,)).fetchone()
        return dict(row) if row else None

    def command(self, web_id):
        with self.transaction():
            return self._command(web_id)

    def reserve(self, web_id, target):
        with self.transaction(write=True):
            existing = self._command(web_id)
            if existing:
                return existing, False
            self._require_writable()
            busy = self._busy()
            self.db.execute(
                """INSERT INTO commands
                   (web_id, target, requested_at, outcome, error_reason, finished_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (web_id, target, utc_now(), "busy" if busy else "pending",
                 "request_in_progress" if busy else None, utc_now() if busy else None),
            )
            return self._command(web_id), not busy

    def before_send(self, web_id, rid, frame):
        with self.transaction(write=True):
            self._require_writable()
            self.db.execute(
                "UPDATE commands SET rid = ?, tx_frame = ? WHERE web_id = ?",
                (rid, frame, web_id),
            )

    def _require_writable(self):
        if self.storage_status != "ready":
            raise StorageUnavailable

    def finish(self, web_id, result):
        with self.transaction(write=True):
            self.db.execute(
                """UPDATE commands
                   SET rid = coalesce(rid, ?), sent_frame = ?, rx_frame = ?, received_at = ?,
                       outcome = ?, effect = ?, result_state = ?, error_reason = ?, finished_at = ?
                   WHERE web_id = ? AND outcome = 'pending'""",
                (result.rid, result.sent_frame, result.received_frame, utc_text(result.received_at),
                 result.status, result.effect, result.state, result.error, utc_now(), web_id),
            )

    def record(self, event):
        with self.transaction(write=True):
            self._append(event)

    def _append(self, event):
        current = self._current()["state"]
        if event.kind in {"STATE", "OK"} or (event.kind == "KEYPAD" and current is not None):
            current = event.state
        elif event.kind == "UNKNOWN":
            current = None

        source, label, web_id = "SERIAL", None, None
        if event.kind == "KEYPAD":
            source, label = "KEYPAD", "문 열림"
        elif event.kind == "OK":
            source = "REMOTE"
            if event.effect == "CHANGED":
                label = "문 열림" if event.state == State.UNLOCKED else "문 닫힘"
        if event.rid is not None:
            request = self.db.execute(
                "SELECT web_id FROM commands WHERE rid = ?", (event.rid,),
            ).fetchone()
            if request:
                web_id = request["web_id"]

        self.db.execute(
            """INSERT INTO events (kind, source, state, received_at, recorded_at, frame, web_id,
               rid, effect, reason, label, serial_status, current_state)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (event.kind, source, event.state, utc_text(event.received_at), utc_now(), event.frame,
             web_id, event.rid, event.effect, event.reason, label,
             "ready" if current is not None else "unavailable", current),
        )

    def _current(self):
        row = self.db.execute(
            """SELECT seq AS cursor, serial_status, current_state AS state
               FROM events ORDER BY seq DESC LIMIT 1"""
        ).fetchone()
        return dict(row) if row else {"cursor": 0, "serial_status": "unavailable", "state": None}

    def _busy(self):
        return self.db.execute(
            "SELECT 1 FROM commands WHERE outcome = 'pending'"
        ).fetchone() is not None

    def snapshot(self):
        with self.transaction():
            return {**self._availability(), "history": self._history(None, 50)[0]}

    def _availability(self):
        current = self._current()
        if self.storage_status == "unavailable":
            current.update(serial_status="unavailable", state=None)
        return {**current, "busy": self._busy(), "storage_status": self.storage_status}

    def _history(self, before, limit):
        rows = self.db.execute(
            """SELECT * FROM events WHERE label IS NOT NULL AND (? IS NULL OR seq < ?)
               ORDER BY seq DESC LIMIT ?""",
            (before, before, limit + 1),
        ).fetchall()
        return [dict(row) for row in reversed(rows[:limit])], len(rows) > limit

    def history(self, before, limit):
        with self.transaction():
            rows, more = self._history(before, limit)
            return {"history": rows, "has_more": more}

    def _events(self, after):
        return self.db.execute(
            "SELECT * FROM events WHERE seq > ? ORDER BY seq LIMIT 100", (after,),
        ).fetchall()

    def updates(self, after, stop, wait, last_storage):
        with self.changed:
            rows = self._events(after)
            if not rows and wait > 0 and last_storage == self.storage_status and not stop.is_set():
                self.changed.wait(wait)
                rows = self._events(after)
            return [dict(row) for row in rows], self._availability()
