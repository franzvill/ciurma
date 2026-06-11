"""M1 tests: file locks, messaging, progress/lease/release, plain-HTTP routes, hooks."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import contextmanager

import pytest

from hub import db
from hub.server import (
    claim_files,
    claim_task,
    complete_task,
    create_task,
    get_peer_activity,
    heartbeat,
    list_locks,
    read_inbox,
    register_session,
    release_files,
    release_task,
    renew_lease,
    send_message,
    update_progress,
)
from test_m0 import _free_port, _wait_port, make_task, register

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOKS = os.path.join(REPO, "client", "hooks")


@contextmanager
def hub_server(db_path, token="tok-m1"):
    """A real hub subprocess on a free port; yields (base_url, auth headers dict)."""
    port = _free_port()
    env = {**os.environ, "CIURMA_TOKEN": token, "CIURMA_PORT": str(port), "CIURMA_DB": str(db_path)}
    proc = subprocess.Popen([sys.executable, "-m", "hub.server"], env=env, cwd=REPO,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        _wait_port(port, proc)
        yield f"http://127.0.0.1:{port}", {"Authorization": f"Bearer {token}"}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def seed_alice_lock(base, hdrs, paths=("src/auth",)):
    """Over real MCP: register alice, create+claim a task, lock paths. Returns task id."""
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    async def go():
        async with Client(StreamableHttpTransport(f"{base}/mcp", headers=hdrs)) as c:
            sid = (await c.call_tool("register_session",
                                     {"name": "alice", "machine": "ci"})).data["session_id"]
            tid = (await c.call_tool("create_task",
                                     {"title": "t", "description": "d"})).data["task"]["id"]
            assert (await c.call_tool("claim_task",
                                      {"session_id": sid, "task_id": tid})).data["ok"]
            assert (await c.call_tool("claim_files",
                                      {"session_id": sid, "paths": list(paths)})).data["ok"]
            return tid

    return asyncio.run(go())


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    path = str(tmp_path / "ciurma-test.db")
    monkeypatch.setattr(db, "DB_PATH", path)
    db.init_db()
    return path


def claimed_session(name="alice", machine="laptop"):
    sid = register(name, machine)
    tid = make_task(f"task-{name}", "d")
    assert claim_task(session_id=sid, task_id=tid)["ok"]
    return sid, tid


# --- file locks ----------------------------------------------------------------

def test_claim_files_requires_claimed_task_and_normalizes(tmp_db):
    sid = register()
    r = claim_files(session_id=sid, paths=["src/auth"])
    assert r["ok"] is False and r["code"] == "NOT_OWNER"

    tid = make_task()
    assert claim_task(session_id=sid, task_id=tid)["ok"]
    r = claim_files(session_id=sid, paths=["./src//auth/", "docs"])
    assert r["ok"] is True and r["task_id"] == tid
    assert r["locks"] == ["docs", "src/auth"]  # normalized: no ./, no //, no trailing /

    assert claim_files(session_id=sid, paths=[])["code"] == "BAD_INPUT"
    assert claim_files(session_id=sid, paths=["//"])["code"] == "BAD_INPUT"
    assert claim_files(session_id="nope", paths=["x"])["code"] == "UNKNOWN_SESSION"


def test_claim_files_conflicts_at_segment_boundary_all_or_nothing(tmp_db):
    a, ta = claimed_session("alice")
    b, _ = claimed_session("bob", "desktop")
    assert claim_files(session_id=a, paths=["src/auth"])["ok"]

    # src/auth2 does NOT conflict with src/auth; src/auth/token.py does.
    assert claim_files(session_id=b, paths=["src/auth2"])["ok"]
    r = claim_files(session_id=b, paths=["lib/ok", "src/auth/token.py"])
    assert r["ok"] is False and r["code"] == "LOCKED"
    assert r["path_prefix"] == "src/auth" and r["owner"] == "alice"
    assert r["owner_task"]["id"] == ta  # the task the lock is tied to
    # All-or-nothing: the non-conflicting path was not locked either.
    held = {l["path_prefix"] for l in list_locks()["locks"]}
    assert held == {"src/auth", "src/auth2"}

    # Re-claiming your own prefix is fine and not duplicated.
    assert claim_files(session_id=a, paths=["src/auth"])["locks"] == ["src/auth"]


def test_conflict_matrix_exact_normalized_and_reverse(tmp_db):
    a, ta = claimed_session("alice")
    b, _ = claimed_session("bob", "desktop")
    assert claim_files(session_id=a, paths=["src/auth"])["ok"]

    # Exact same prefix from a peer conflicts.
    r = claim_files(session_id=b, paths=["src/auth"])
    assert r["ok"] is False and r["code"] == "LOCKED" and r["owner"] == "alice"
    # A differently-spelled but normalization-equal prefix (./src/auth/) conflicts too.
    r = claim_files(session_id=b, paths=["./src/auth/"])
    assert r["code"] == "LOCKED" and r["path_prefix"] == "src/auth"
    # Reverse containment: a parent prefix conflicts with an existing child lock.
    assert claim_files(session_id=b, paths=["src"])["code"] == "LOCKED"
    # Sibling sharing a string prefix is free.
    assert claim_files(session_id=b, paths=["src/auth2"])["ok"]
    # Same-session re-claim of an equal-after-normalization prefix is not a conflict.
    assert claim_files(session_id=a, paths=["./src//auth/"])["locks"] == ["src/auth"]


def test_release_files_listed_or_all(tmp_db):
    sid, _ = claimed_session()
    assert claim_files(session_id=sid, paths=["a", "b", "c"])["ok"]
    r = release_files(session_id=sid, paths=["./b/"])
    assert r["ok"] and r["released"] == 1 and r["locks"] == ["a", "c"]
    r = release_files(session_id=sid)
    assert r["released"] == 2 and r["locks"] == []


def test_locks_visible_in_peer_activity_and_register(tmp_db):
    sid, tid = claimed_session("alice")
    assert claim_files(session_id=sid, paths=["src"])["ok"]
    acts = {s["name"]: s for s in get_peer_activity()["sessions"]}
    assert acts["alice"]["locks"] == ["src"]
    assert acts["alice"]["current_task"]["task_id"] == tid
    peers = register_session(name="bob", machine="desktop")["peers"]
    assert [p["locks"] for p in peers if p["name"] == "alice"] == [["src"]]
    locks = list_locks()["locks"]
    assert locks == [{"path_prefix": "src", "session_name": "alice", "task_id": tid}]


def test_locks_drop_on_complete_release_and_lease_expiry(tmp_db):
    sid, tid = claimed_session()
    assert claim_files(session_id=sid, paths=["src"])["ok"]
    assert complete_task(session_id=sid, task_id=tid, summary="s", branch="b")["ok"]
    assert list_locks()["locks"] == []

    tid2 = make_task("t2", "d")
    assert claim_task(session_id=sid, task_id=tid2)["ok"]
    assert claim_files(session_id=sid, paths=["lib"])["ok"]
    assert release_task(session_id=sid, task_id=tid2, reason="switching")["ok"]
    assert list_locks()["locks"] == []

    tid3 = make_task("t3", "d")
    assert claim_task(session_id=sid, task_id=tid3)["ok"]
    assert claim_files(session_id=sid, paths=["etc"])["ok"]
    con = sqlite3.connect(tmp_db)
    con.execute("UPDATE tasks SET lease_expires_at=datetime('now','-1 minute') WHERE id=?", (tid3,))
    con.commit(), con.close()
    assert renew_lease(session_id=sid, task_id=tid3)["code"] == "NOT_OWNER"  # sweep reopened it
    assert update_progress(session_id=sid, task_id=tid3, note="x")["code"] == "NOT_OWNER"
    assert list_locks()["locks"] == []


# --- progress / lease / release --------------------------------------------------

def test_update_progress_renews_lease_and_heartbeat(tmp_db):
    sid, tid = claimed_session()
    con = sqlite3.connect(tmp_db)
    con.execute("UPDATE tasks SET lease_expires_at=datetime('now','+1 minute') WHERE id=?", (tid,))
    con.execute("UPDATE sessions SET last_seen=datetime('now','-5 minutes') WHERE id=?", (sid,))
    con.commit(), con.close()

    r = update_progress(session_id=sid, task_id=tid, note="halfway")
    assert r["ok"] and r["task"]["lease_expires_at"] > r["task"]["updated_at"]
    con = sqlite3.connect(tmp_db)
    lease, seen, note = con.execute(
        "SELECT t.lease_expires_at, s.last_seen,"
        " (SELECT note FROM progress WHERE task_id=t.id ORDER BY id DESC LIMIT 1)"
        " FROM tasks t, sessions s WHERE t.id=? AND s.id=?", (tid, sid)).fetchone()
    con.close()
    assert note == "halfway"
    assert lease > seen  # lease pushed TASK_LEASE_MIN ahead; last_seen refreshed to now

    assert update_progress(session_id=sid, task_id=tid, note=" ")["code"] == "BAD_INPUT"
    assert update_progress(session_id="ghost", task_id=tid, note="x")["code"] == "UNKNOWN_SESSION"


def test_renew_lease_extends(tmp_db):
    sid, tid = claimed_session()
    con = sqlite3.connect(tmp_db)
    con.execute("UPDATE tasks SET lease_expires_at=datetime('now','+1 minute') WHERE id=?", (tid,))
    con.commit(), con.close()
    assert renew_lease(session_id=sid, task_id=tid)["ok"]
    con = sqlite3.connect(tmp_db)
    (mins_left,) = con.execute("SELECT (julianday(lease_expires_at) - julianday('now'))*24*60"
                               " FROM tasks WHERE id=?", (tid,)).fetchone()
    con.close()
    assert mins_left > 1.5  # pushed well past the backdated +1 minute, toward TASK_LEASE_MIN


def test_lost_lease_says_so(tmp_db):
    owner, intruder = register("alice"), register("bob", "desktop")
    tid = make_task()
    assert claim_task(session_id=owner, task_id=tid)["ok"]
    r = update_progress(session_id=intruder, task_id=tid, note="mine now")
    assert r["code"] == "NOT_OWNER" and "lease" in r["message"] and "re-read" in r["message"]
    assert renew_lease(session_id=owner, task_id="T-404")["code"] == "NOT_FOUND"
    assert release_task(session_id=intruder, task_id=tid)["code"] == "NOT_OWNER"


def test_release_task_reopens_and_keeps_progress(tmp_db):
    sid, tid = claimed_session()
    assert update_progress(session_id=sid, task_id=tid, note="started")["ok"]
    r = release_task(session_id=sid, task_id=tid, reason="too big")
    assert r["ok"] and r["task"]["state"] == "open" and r["task"]["owner_session_id"] is None
    con = sqlite3.connect(tmp_db)
    notes = [n for (n,) in con.execute(
        "SELECT note FROM progress WHERE task_id=? ORDER BY id", (tid,))]
    con.close()
    assert notes == ["started", "released: too big"]
    assert claim_task(session_id=sid, task_id=tid)["ok"]  # claimable again


# --- messaging --------------------------------------------------------------------

def test_direct_message_and_inbox_marks_read(tmp_db):
    alice, bob = register("alice"), register("bob", "desktop")
    assert send_message(session_id=alice, to="ghost", body="x")["code"] == "NOT_FOUND"
    assert send_message(session_id=alice, to="bob", body=" ")["code"] == "BAD_INPUT"
    r = send_message(session_id=alice, to="bob", body="API changed in auth.ts")
    assert r["ok"] and r["delivered"] == 1 and r["recipients"] == ["bob"]

    inbox = read_inbox(session_id=bob)
    assert [m["body"] for m in inbox["messages"]] == ["API changed in auth.ts"]
    assert inbox["messages"][0]["sender"] == "alice"
    assert read_inbox(session_id=bob)["messages"] == []          # marked read atomically
    assert len(read_inbox(session_id=bob, unread_only=False)["messages"]) == 1
    assert read_inbox(session_id=alice)["messages"] == []        # sender got nothing


def test_broadcast_one_row_per_active_peer(tmp_db):
    alice = register("alice")
    register("bob", "desktop")
    register("carol", "vm")
    r = send_message(session_id=alice, to="*", body="rebased main")
    assert r["ok"] and r["delivered"] == 2 and sorted(r["recipients"]) == ["bob", "carol"]
    con = sqlite3.connect(tmp_db)
    n = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    con.close()
    assert n == 2  # one row per active recipient, none for the sender


def test_unread_counts_reflect_real_messages(tmp_db):
    alice, bob = register("alice"), register("bob", "desktop")
    assert heartbeat(session_id=bob)["unread_messages"] == 0
    assert send_message(session_id=alice, to="bob", body="direct")["ok"]
    assert send_message(session_id=alice, to="*", body="broadcast")["ok"]
    assert heartbeat(session_id=bob)["unread_messages"] == 2
    assert register_session(name="bob", machine="desktop")["unread_messages"] == 2
    assert heartbeat(session_id=alice)["unread_messages"] == 0  # sender gets nothing
    assert len(read_inbox(session_id=bob)["messages"]) == 2
    assert heartbeat(session_id=bob)["unread_messages"] == 0    # read = no longer unread


# --- plain-HTTP routes (same Bearer boundary, same query functions) ---------------

def test_http_routes_locks_and_tasks(tmp_path):
    import httpx
    with hub_server(tmp_path / "m1.db") as (base, hdrs):
        # The Bearer middleware covers the custom routes, not just /mcp.
        assert httpx.get(f"{base}/locks").status_code == 401
        assert httpx.get(f"{base}/tasks").status_code == 401
        assert httpx.get(f"{base}/locks", headers=hdrs).json() == {"ok": True, "locks": []}
        assert httpx.get(f"{base}/tasks?state=open", headers=hdrs).json() == \
            {"ok": True, "tasks": []}
        bad = httpx.get(f"{base}/tasks?state=bogus", headers=hdrs)
        assert bad.status_code == 400 and bad.json()["code"] == "BAD_INPUT"

        # Seed real state over MCP, then read it back over plain HTTP.
        tid = seed_alice_lock(base, hdrs)
        assert httpx.get(f"{base}/locks", headers=hdrs).json()["locks"] == \
            [{"path_prefix": "src/auth", "session_name": "alice", "task_id": tid}]
        tasks = httpx.get(f"{base}/tasks?state=claimed", headers=hdrs).json()["tasks"]
        assert [t["id"] for t in tasks] == [tid]
        assert httpx.get(f"{base}/tasks?state=open", headers=hdrs).json()["tasks"] == []
        assert len(httpx.get(f"{base}/tasks", headers=hdrs).json()["tasks"]) == 1


# --- hooks end-to-end (the M1 exit criterion) --------------------------------------

def run_hook(script, stdin_text, env_extra):
    return subprocess.run(["bash", os.path.join(HOOKS, script)], input=stdin_text,
                          env={**os.environ, **env_extra}, capture_output=True,
                          text=True, timeout=15)


def edit_payload(path):
    return json.dumps({"tool_name": "Edit", "tool_input": {"file_path": path}})


def test_pre_edit_lock_check_blocks_peer_allows_self_and_fails_open(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    with hub_server(tmp_path / "hook.db", token="tok-hook") as (base, hdrs):
        tid = seed_alice_lock(base, hdrs)  # alice locks src/auth
        env = {"CIURMA_URL": base, "CIURMA_TOKEN": "tok-hook",
               "CIURMA_SESSION_NAME": "bob", "CLAUDE_PROJECT_DIR": str(proj)}
        locked = edit_payload(f"{proj}/src/auth/token.py")

        # Session B editing under alice's prefix -> blocked (exit 2), stderr names the owner.
        r = run_hook("pre_edit_lock_check.sh", locked, env)
        assert r.returncode == 2, f"expected block, got rc={r.returncode} err={r.stderr!r}"
        assert "alice" in r.stderr and tid in r.stderr and "src/auth" in r.stderr

        # The lock owner's own session is never blocked by its own lock.
        r = run_hook("pre_edit_lock_check.sh", locked, {**env, "CIURMA_SESSION_NAME": "alice"})
        assert r.returncode == 0

        # Unlocked path -> allowed. (src/auth2 also proves segment-boundary matching.)
        for free in (f"{proj}/docs/readme.md", f"{proj}/src/auth2/x.py"):
            r = run_hook("pre_edit_lock_check.sh", edit_payload(free), env)
            assert r.returncode == 0, f"{free}: rc={r.returncode} err={r.stderr!r}"

    # Server stopped -> fail OPEN (advisory locks must never stop solo work).
    r = run_hook("pre_edit_lock_check.sh", locked, env)
    assert r.returncode == 0


def test_session_start_brief_prints_board_and_fails_silent(tmp_path):
    with hub_server(tmp_path / "brief.db", token="tok-brief") as (base, hdrs):
        tid = seed_alice_lock(base, hdrs)
        env = {"CIURMA_URL": base, "CIURMA_TOKEN": "tok-brief"}
        r = run_hook("session_start_brief.sh", "", env)
        assert r.returncode == 0
        assert "Ciurma board" in r.stdout and "register_session" in r.stdout
        assert "src/auth" in r.stdout and "alice" in r.stdout and tid in r.stdout
        assert "(none)" in r.stdout  # no open tasks: the claimed one isn't listed as open

    # Hub down -> exit 0 with no output (nothing injected into context).
    r = run_hook("session_start_brief.sh", "", env)
    assert r.returncode == 0 and r.stdout == "" and r.stderr == ""
