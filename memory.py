import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from typing import Any

from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

DB_PATH = os.getenv("MEMORY_DB", "./data/memory.db")
_db_initialized = False

_SCHEMA = """
CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL,
    name TEXT,
    profile_json TEXT,
    status TEXT,
    slot TEXT,
    event_id TEXT,
    source TEXT,
    processed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_candidates_email ON candidates(email);
CREATE INDEX IF NOT EXISTS idx_candidates_processed ON candidates(processed_at);

CREATE TABLE IF NOT EXISTS graph_checkpoints (
    thread_id TEXT PRIMARY KEY,
    checkpoint_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS processed_files (
    file_id TEXT PRIMARY KEY,
    processed_at TEXT NOT NULL
);
"""


def _ensure_db() -> None:
    global _db_initialized
    if _db_initialized:
        return
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.executescript(_SCHEMA)
        conn.commit()
    finally:
        conn.close()
    _db_initialized = True


@contextmanager
def _connect():
    _ensure_db()
    conn = sqlite3.connect(DB_PATH)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def save_candidate(
    profile: dict,
    status: str,
    source: str = "",
    slot: str = "",
    event_id: str = "",
) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO candidates (email, name, profile_json, status, slot, event_id, source, processed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                profile.get("email", ""),
                profile.get("name", ""),
                json.dumps(profile),
                status,
                slot,
                event_id,
                source,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
    logger.debug("Saved candidate %s to memory", profile.get("email"))


ACTIVE_DUPLICATE_STATUSES = {"interview scheduled"}


def get_latest_status(email: str) -> str | None:
    if not email:
        return None
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT status FROM candidates
            WHERE lower(email)=lower(?)
            ORDER BY id DESC LIMIT 1
            """,
            (email,),
        ).fetchone()
    return row[0] if row else None


def is_duplicate(email: str) -> bool:
    """Block only if this email already has a scheduled interview."""
    status = get_latest_status(email)
    return status in ACTIVE_DUPLICATE_STATUSES if status else False


def update_candidate_status(email: str, status: str) -> None:
    with _connect() as conn:
        conn.execute(
            """
            UPDATE candidates SET status=?
            WHERE id = (
                SELECT id FROM candidates WHERE lower(email)=lower(?)
                ORDER BY id DESC LIMIT 1
            )
            """,
            (status, email),
        )


def get_candidates_today() -> list[dict]:
    today = date.today().isoformat()
    with _connect() as conn:
        rows = conn.execute(
            "SELECT name, email, status, processed_at FROM candidates WHERE processed_at LIKE ?",
            (f"{today}%",),
        ).fetchall()
    return [{"name": r[0], "email": r[1], "status": r[2], "processed_at": r[3]} for r in rows]


def get_all_candidates(limit: int = 50) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT name, email, status, slot, processed_at, profile_json
            FROM candidates ORDER BY id DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
    result = []
    for r in rows:
        entry = {
            "name": r[0],
            "email": r[1],
            "status": r[2],
            "slot": r[3],
            "processed_at": r[4],
        }
        if r[5]:
            entry["profile"] = json.loads(r[5])
        result.append(entry)
    return result


def find_candidate_by_name(name: str) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT name, email, status, slot, profile_json
            FROM candidates WHERE lower(name) LIKE lower(?) ORDER BY id DESC LIMIT 1
            """,
            (f"%{name}%",),
        ).fetchone()
    if not row:
        return None
    entry = {"name": row[0], "email": row[1], "status": row[2], "slot": row[3]}
    if row[4]:
        entry["profile"] = json.loads(row[4])
    return entry


def mark_file_processed(file_id: str) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO processed_files (file_id, processed_at) VALUES (?, ?)",
            (file_id, datetime.now().isoformat(timespec="seconds")),
        )


def is_file_processed(file_id: str) -> bool:
    with _connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM processed_files WHERE file_id=?",
            (file_id,),
        ).fetchone()
    return row is not None


def save_checkpoint(thread_id: str, data: dict[str, Any]) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO graph_checkpoints (thread_id, checkpoint_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(thread_id) DO UPDATE SET
                checkpoint_json=excluded.checkpoint_json,
                updated_at=excluded.updated_at
            """,
            (thread_id, json.dumps(data), datetime.now().isoformat(timespec="seconds")),
        )


def load_checkpoint(thread_id: str) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT checkpoint_json FROM graph_checkpoints WHERE thread_id=?",
            (thread_id,),
        ).fetchone()
    if row:
        return json.loads(row[0])
    return None


def delete_checkpoint(thread_id: str) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM graph_checkpoints WHERE thread_id=?", (thread_id,))
