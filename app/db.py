"""SQLite persistence.

Idempotency lives here: `decide()` only updates a row that is still
'pending' (compare-and-set in a single UPDATE). If an approver double-clicks,
or two approvers click at once, exactly one click wins and the rest are no-ops.
"""

import os
import sqlite3
import time
from collections.abc import Generator
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    requester_id TEXT NOT NULL,
    item         TEXT NOT NULL,
    reason       TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'approved', 'rejected')),
    decided_by   TEXT,
    channel_id   TEXT,
    message_ts   TEXT,
    created_at   REAL NOT NULL,
    decided_at   REAL
);

CREATE TABLE IF NOT EXISTS seen_signatures (
    signature TEXT PRIMARY KEY,
    seen_at   REAL NOT NULL
);
"""


def db_path() -> str:
    return os.getenv("DB_PATH", "requests.db")


@contextmanager
def connect() -> Generator[sqlite3.Connection]:
    conn = sqlite3.connect(db_path(), timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()  # uncommitted work is rolled back on error


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


def ping() -> None:
    with connect() as conn:
        conn.execute("SELECT 1").fetchone()


def create_request(requester_id: str, item: str, reason: str) -> dict:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO requests (requester_id, item, reason, created_at) VALUES (?, ?, ?, ?)",
            (requester_id, item, reason, time.time()),
        )
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


def get_request(request_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
    return dict(row) if row else None


def attach_message(request_id: int, channel_id: str, message_ts: str) -> None:
    """Remember where the approval message lives so we can edit it later."""
    with connect() as conn:
        conn.execute(
            "UPDATE requests SET channel_id = ?, message_ts = ? WHERE id = ?",
            (channel_id, message_ts, request_id),
        )


def decide(request_id: int, status: str, approver_id: str) -> dict | None:
    """Move a pending request to approved/rejected.

    Returns the updated row if *this* call made the transition, or None if the
    request doesn't exist or was already decided (the idempotent no-op case).
    """
    if status not in ("approved", "rejected"):
        raise ValueError(f"invalid status: {status}")
    with connect() as conn:
        cur = conn.execute(
            "UPDATE requests SET status = ?, decided_by = ?, decided_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (status, approver_id, time.time(), request_id),
        )
        if cur.rowcount != 1:
            return None
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
    return dict(row)


def remember_signature(signature: str, max_age: int) -> bool:
    """Record a signature. Returns False if it was already seen (a replay).

    Entries older than `max_age` are pruned: past that point the timestamp
    check in security.py rejects the request on its own.
    """
    now = time.time()
    with connect() as conn:
        conn.execute("DELETE FROM seen_signatures WHERE seen_at < ?", (now - max_age,))
        cur = conn.execute(
            "INSERT OR IGNORE INTO seen_signatures (signature, seen_at) VALUES (?, ?)",
            (signature, now),
        )
        return cur.rowcount == 1
