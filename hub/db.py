"""SQLite layer for the Ciurma hub: connections, BEGIN IMMEDIATE transactions, sweep, row helpers.

All timestamps are computed hub-side via SQLite datetime('now'); clients never send times.
"""
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

# Config (ARCHITECTURE.md §3.7) — environment variables only.
DB_PATH = os.environ.get("CIURMA_DB", "./ciurma.db")
HEARTBEAT_TTL_MIN = int(os.environ.get("CIURMA_HEARTBEAT_TTL_MIN", "10"))
TASK_LEASE_MIN = int(os.environ.get("CIURMA_TASK_LEASE_MIN", "60"))
_SCHEMA = Path(__file__).with_name("schema.sql")

def connect() -> sqlite3.Connection:
    """Open a connection with explicit transaction control (isolation_level=None)."""
    con = sqlite3.connect(DB_PATH, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con

def init_db() -> None:
    """Bootstrap the schema from schema.sql (idempotent)."""
    with closing(connect()) as con:
        con.executescript(_SCHEMA.read_text())

def sweep(con) -> None:
    """Expire stale leases/sessions, inside every transaction (no background threads). Lock
    cleanup keys on TASK state, not session. Progress notes are never deleted (PRD §7.2)."""
    con.execute("UPDATE tasks SET state='open', owner_session_id=NULL, lease_expires_at=NULL,"
                " updated_at=datetime('now')"
                " WHERE state='claimed' AND lease_expires_at < datetime('now')")
    con.execute("DELETE FROM file_locks WHERE task_id NOT IN"
                " (SELECT id FROM tasks WHERE state='claimed')")
    con.execute("UPDATE sessions SET status='stale' WHERE status='active'"
                " AND last_seen < datetime('now', ?)", (f"-{HEARTBEAT_TTL_MIN} minutes",))

@contextmanager
def tx():
    """One BEGIN IMMEDIATE transaction per tool call — reads included, so every surface serves
    post-sweep state (PRD §8: sweep on any request). The write lock is taken up front, so
    concurrent mutations serialize (G2); a fresh connection per tx keeps threads apart."""
    with closing(connect()) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            sweep(con)
            yield con
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise

def rows(con, sql: str, params=()) -> list[dict]:
    return [dict(r) for r in con.execute(sql, params).fetchall()]

def row(con, sql: str, params=()) -> dict | None:
    r = con.execute(sql, params).fetchone()
    return dict(r) if r else None
