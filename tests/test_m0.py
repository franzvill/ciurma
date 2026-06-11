"""M0 exit-criteria tests for the Ciurma hub.

Logic tests call the tool functions directly against a temp SQLite db
(fastmcp's @mcp.tool returns the plain function, so no HTTP is needed).
One end-to-end smoke test exercises the real streamable-HTTP transport.
"""

import asyncio
import os
import socket
import subprocess
import sqlite3
import sys
import threading
import time

import pytest

from hub import db, server
from hub.server import (
    claim_task,
    complete_task,
    create_task,
    heartbeat,
    list_tasks,
    register_session,
)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    """Point the db layer at a fresh temp database for each test."""
    path = str(tmp_path / "ciurma-test.db")
    monkeypatch.setattr(db, "DB_PATH", path)
    db.init_db()
    return path


def register(name="alice", machine="laptop"):
    r = register_session(name=name, machine=machine)
    assert r["ok"] is True
    return r["session_id"]


def make_task(title="t", description="d", **kw):
    r = create_task(title=title, description=description, **kw)
    assert r["ok"] is True
    return r["task"]["id"]


def get_task(path, task_id):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        return dict(con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())
    finally:
        con.close()


# --- 1. atomic claim ---------------------------------------------------------

def test_atomic_claim_exactly_one_winner(tmp_db):
    s1, s2 = register("alice"), register("bob", "desktop")
    tid = make_task()
    barrier = threading.Barrier(2)
    results = {}

    def attempt(key, sid):
        barrier.wait()
        results[key] = claim_task(session_id=sid, task_id=tid)

    threads = [threading.Thread(target=attempt, args=(k, s))
               for k, s in (("a", s1), ("b", s2))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    oks = [r for r in results.values() if r["ok"]]
    losses = [r for r in results.values() if not r["ok"]]
    assert len(oks) == 1, f"expected exactly one winner, got {results}"
    assert len(losses) == 1
    assert losses[0]["code"] == "ALREADY_CLAIMED"
    assert losses[0]["owner"] in ("alice", "bob")  # loser is told who won
    assert oks[0]["task"]["state"] == "claimed"


# --- 2. lease expiry sweep ---------------------------------------------------

def test_lease_expiry_reopens_task(tmp_db):
    sid = register()
    tid = make_task()
    assert claim_task(session_id=sid, task_id=tid)["ok"]

    # Force the lease into the past, hub-side.
    con = sqlite3.connect(tmp_db)
    con.execute("UPDATE tasks SET lease_expires_at = datetime('now', '-1 minute') WHERE id=?",
                (tid,))
    con.commit()
    con.close()

    # Any mutating call runs the sweep inside its transaction.
    assert heartbeat(session_id=sid)["ok"]

    t = get_task(tmp_db, tid)
    assert t["state"] == "open"
    assert t["owner_session_id"] is None
    assert t["lease_expires_at"] is None

    # And the task is claimable again.
    assert claim_task(session_id=sid, task_id=tid)["ok"]


# --- 3. idempotent register --------------------------------------------------

def test_register_session_idempotent(tmp_db):
    r1 = register_session(name="alice", machine="laptop")
    r2 = register_session(name="alice", machine="laptop")
    assert r1["ok"] and r2["ok"]
    assert r1["session_id"] == r2["session_id"]
    # A different machine is a different session.
    r3 = register_session(name="alice", machine="desktop")
    assert r3["session_id"] != r1["session_id"]
    # Envelope bundles the board snapshot and peers.
    assert isinstance(r2["board"], list) and isinstance(r2["peers"], list)


# --- 4. depends_on gating ----------------------------------------------------

def test_depends_unsatisfied_then_satisfied(tmp_db):
    sid = register()
    a = make_task("A", "task a")
    b = make_task("B", "task b", depends_on=[a])

    r = claim_task(session_id=sid, task_id=b)
    assert r["ok"] is False and r["code"] == "DEPENDS_UNSATISFIED"
    assert r["unmet"] == [a]

    assert claim_task(session_id=sid, task_id=a)["ok"]
    assert complete_task(session_id=sid, task_id=a, summary="done", branch="ciurma/alice/" + a)["ok"]

    r = claim_task(session_id=sid, task_id=b)
    assert r["ok"] is True
    assert r["task"]["state"] == "claimed"


# --- 5. complete_task ownership ----------------------------------------------

def test_complete_task_owner_and_non_owner(tmp_db):
    owner, intruder = register("alice"), register("bob", "desktop")
    tid = make_task()
    assert claim_task(session_id=owner, task_id=tid)["ok"]

    r = complete_task(session_id=intruder, task_id=tid, summary="s", branch="b")
    assert r["ok"] is False and r["code"] == "NOT_OWNER"

    # An unregistered session is told so, not pointed at lease-expiry recovery.
    r = complete_task(session_id="not-a-session", task_id=tid, summary="s", branch="b")
    assert r["ok"] is False and r["code"] == "UNKNOWN_SESSION"

    r = complete_task(session_id=owner, task_id=tid,
                      summary="implemented the thing", branch="ciurma/alice/" + tid,
                      verified=True, verification_note="pytest green")
    assert r["ok"] is True
    t = r["task"]
    assert t["state"] == "done"
    assert t["summary"] == "implemented the thing"
    assert t["branch"] == "ciurma/alice/" + tid
    assert t["verified"] is True

    # Unknown task and missing summary/branch are distinct errors.
    assert complete_task(session_id=owner, task_id="T-999", summary="s", branch="b")["code"] == "NOT_FOUND"
    assert complete_task(session_id=owner, task_id=tid, summary=" ", branch="b")["code"] == "BAD_INPUT"


# --- 6. task id minting --------------------------------------------------------

def test_task_ids_sequential_zero_padded(tmp_db):
    ids = [make_task(f"t{i}", "d") for i in range(11)]
    assert ids[:3] == ["T-001", "T-002", "T-003"]
    assert ids[8:11] == ["T-009", "T-010", "T-011"]  # padding survives the 2-digit boundary
    # Treated as opaque downstream: list_tasks returns them verbatim.
    listed = [t["id"] for t in list_tasks()["tasks"]]
    assert set(ids) == set(listed)


# --- 6b. response shapes: ISO-8601 timestamps, computed unread count ------------

def test_timestamps_are_iso8601_utc(tmp_db):
    sid = register()
    tid = make_task()
    t = claim_task(session_id=sid, task_id=tid)["task"]
    for k in ("created_at", "updated_at", "lease_expires_at"):
        assert "T" in t[k] and t[k].endswith("Z"), f"{k}={t[k]!r} is not ISO-8601 UTC"
    peers = register_session(name="bob", machine="desktop")["peers"]
    assert peers and "T" in peers[0]["last_seen"] and peers[0]["last_seen"].endswith("Z")


def test_unread_messages_counted(tmp_db):
    sid = register("alice")
    assert heartbeat(session_id=sid)["unread_messages"] == 0
    con = sqlite3.connect(tmp_db)
    con.execute("INSERT INTO messages (from_session, to_session, body, created_at)"
                " VALUES (?, 'alice', 'hi', datetime('now'))", (sid,))
    con.commit()
    con.close()
    assert heartbeat(session_id=sid)["unread_messages"] == 1
    assert register_session(name="alice", machine="laptop")["unread_messages"] == 1
    assert register_session(name="bob", machine="desktop")["unread_messages"] == 0


# --- 7. end-to-end smoke over real streamable HTTP ----------------------------

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_port(port, proc, timeout=20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited: {proc.stderr.read().decode()}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return
        except OSError:
            time.sleep(0.1)
    raise TimeoutError("server never opened its port")


def test_http_smoke(tmp_path):
    port, token = _free_port(), "test-token-123"
    env = {**os.environ, "CIURMA_TOKEN": token, "CIURMA_PORT": str(port),
           "CIURMA_DB": str(tmp_path / "smoke.db")}
    proc = subprocess.Popen([sys.executable, "-m", "hub.server"], env=env, cwd=REPO,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        _wait_port(port, proc)
        url = f"http://127.0.0.1:{port}/mcp"

        # Auth boundary: no token -> 401 with the uniform error envelope.
        import httpx
        resp = httpx.post(url, json={})
        assert resp.status_code == 401
        assert resp.json() == {"ok": False, "code": "UNAUTHORIZED",
                               "message": "missing or invalid bearer token"}

        # Non-ASCII header bytes must also yield a clean 401, never a 500.
        resp = httpx.post(url, json={},
                          headers=httpx.Headers({b"authorization": b"Bearer s\xc3\xa9cret"}))
        assert resp.status_code == 401

        # Real MCP handshake + tool calls with the token.
        from fastmcp import Client
        from fastmcp.client.transports import StreamableHttpTransport

        async def session():
            transport = StreamableHttpTransport(
                url, headers={"Authorization": f"Bearer {token}"})
            async with Client(transport) as client:
                reg = await client.call_tool(
                    "register_session", {"name": "smoke", "machine": "ci"})
                lst = await client.call_tool("list_tasks", {})
                return reg.data, lst.data

        reg, lst = asyncio.run(session())
        assert reg["ok"] is True and isinstance(reg["session_id"], str)
        assert set(reg) >= {"ok", "session_id", "board", "peers", "unread_messages"}
        assert lst == {"ok": True, "tasks": []}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
