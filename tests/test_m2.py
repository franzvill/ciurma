"""M2 tests: stop_autonomous hook matrix + headless run-worker loop.

Same conventions as test_m1: hook scripts run as real subprocesses against a
real hub server subprocess; `claude` is stubbed on PATH for the worker loop
(no real model calls).
"""

import asyncio
import json
import os
import sqlite3
import stat
import subprocess
import sys
import uuid

import pytest

from test_m1 import hub_server  # noqa: F401  (re-exports _free_port/_wait_port chain)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOKS = os.path.join(REPO, "client", "hooks")
STOP_HOOK = os.path.join(HOOKS, "stop_autonomous.sh")
WORKER = os.path.join(REPO, "client", "run-worker.sh")


# --- helpers ---------------------------------------------------------------------

def clean_env(extra):
    """os.environ minus any CIURMA_* leakage, plus the test's own settings."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CIURMA_")}
    env.update(extra)
    return env


def run_stop(stdin_text, env_extra):
    return subprocess.run(["bash", STOP_HOOK], input=stdin_text,
                          env=clean_env(env_extra), capture_output=True,
                          text=True, timeout=15)


def mcp_calls(base, hdrs, calls):
    """Run a sequence of (tool, args) over real MCP; return list of .data."""
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    async def go():
        out = []
        async with Client(StreamableHttpTransport(f"{base}/mcp", headers=hdrs)) as c:
            for tool, args in calls:
                out.append((await c.call_tool(tool, args)).data)
        return out

    return asyncio.run(go())


def seed_open_tasks(base, hdrs, n=2):
    rs = mcp_calls(base, hdrs, [("create_task", {"title": f"m2-task-{i}", "description": "d"})
                                for i in range(n)])
    assert all(r["ok"] for r in rs)
    return [r["task"]["id"] for r in rs]


def complete_all(base, hdrs, task_ids):
    calls = [("register_session", {"name": "m2-finisher", "machine": "ci"})]
    rs = mcp_calls(base, hdrs, calls)
    sid = rs[0]["session_id"]
    for tid in task_ids:
        rs = mcp_calls(base, hdrs, [
            ("claim_task", {"session_id": sid, "task_id": tid}),
            ("complete_task", {"session_id": sid, "task_id": tid,
                               "summary": "s", "branch": f"ciurma/m2-finisher/{tid}"}),
        ])
        assert all(r["ok"] for r in rs)


@pytest.fixture
def stop_sid(request):
    """A unique, charset-safe session_id whose /tmp counter file is cleaned up."""
    sids = []

    def make():
        sid = f"m2-{uuid.uuid4().hex}"
        sids.append(sid)
        return sid

    yield make
    for sid in sids:
        try:
            os.remove(f"/tmp/ciurma-stop-count-{sid}")
        except FileNotFoundError:
            pass


def counter_value(sid):
    try:
        with open(f"/tmp/ciurma-stop-count-{sid}") as f:
            return f.read().strip()
    except FileNotFoundError:
        return None


def stop_stdin(sid, **extra):
    return json.dumps({"session_id": sid, **extra})


# --- 1. stop hook matrix (live server) ---------------------------------------------

def test_stop_hook_inert_unless_autonomous(tmp_path, stop_sid):
    sid = stop_sid()
    with hub_server(tmp_path / "stop.db", token="tok-stop") as (base, hdrs):
        seed_open_tasks(base, hdrs, 1)
        env = {"CIURMA_URL": base, "CIURMA_TOKEN": "tok-stop"}
        # CIURMA_AUTONOMOUS unset -> exit 0, no output, even with open tasks.
        r = run_stop(stop_stdin(sid), env)
        assert r.returncode == 0 and r.stdout == ""
        # Explicitly disabled is also inert.
        r = run_stop(stop_stdin(sid), {**env, "CIURMA_AUTONOMOUS": "0"})
        assert r.returncode == 0 and r.stdout == ""
        assert counter_value(sid) is None  # never touched the counter


def test_stop_hook_blocks_and_counts_per_session(tmp_path, stop_sid):
    sid_a, sid_b = stop_sid(), stop_sid()
    with hub_server(tmp_path / "stop.db", token="tok-stop") as (base, hdrs):
        tids = seed_open_tasks(base, hdrs, 2)
        env = {"CIURMA_URL": base, "CIURMA_TOKEN": "tok-stop", "CIURMA_AUTONOMOUS": "1"}

        r = run_stop(stop_stdin(sid_a), env)
        assert r.returncode == 0, r.stderr
        out = json.loads(r.stdout)  # stdout is valid JSON
        assert out["decision"] == "block"
        assert any(tid in out["reason"] for tid in tids), out["reason"]
        assert counter_value(sid_a) == "1"

        # Consecutive blocked invocation for the SAME session increments.
        r = run_stop(stop_stdin(sid_a), env)
        assert json.loads(r.stdout)["decision"] == "block"
        assert counter_value(sid_a) == "2"

        # A DIFFERENT session_id gets its own counter, starting fresh.
        r = run_stop(stop_stdin(sid_b), env)
        assert json.loads(r.stdout)["decision"] == "block"
        assert counter_value(sid_b) == "1" and counter_value(sid_a) == "2"


def test_stop_hook_allows_stop_when_board_drained(tmp_path, stop_sid):
    sid = stop_sid()
    with hub_server(tmp_path / "stop.db", token="tok-stop") as (base, hdrs):
        tids = seed_open_tasks(base, hdrs, 1)
        complete_all(base, hdrs, tids)  # all tasks done -> no open tasks
        env = {"CIURMA_URL": base, "CIURMA_TOKEN": "tok-stop", "CIURMA_AUTONOMOUS": "1"}
        # Pre-seed a counter to verify the drained-board path resets it.
        with open(f"/tmp/ciurma-stop-count-{sid}", "w") as f:
            f.write("5")
        r = run_stop(stop_stdin(sid), env)
        assert r.returncode == 0 and r.stdout == ""
        assert counter_value(sid) is None  # rm -f on clean stop


def test_stop_hook_fails_open_when_hub_down(tmp_path, stop_sid):
    sid = stop_sid()
    with hub_server(tmp_path / "stop.db", token="tok-stop") as (base, hdrs):
        seed_open_tasks(base, hdrs, 1)
        env = {"CIURMA_URL": base, "CIURMA_TOKEN": "tok-stop", "CIURMA_AUTONOMOUS": "1"}
    # Server stopped: open tasks exist on disk but the hub is unreachable.
    r = run_stop(stop_stdin(sid), env)
    assert r.returncode == 0 and r.stdout == ""  # allow the stop, never strand a session
    assert counter_value(sid) is None            # fail-open does not consume the cap


def test_stop_hook_respects_continue_cap(tmp_path, stop_sid):
    sid = stop_sid()
    with hub_server(tmp_path / "stop.db", token="tok-stop") as (base, hdrs):
        seed_open_tasks(base, hdrs, 1)
        env = {"CIURMA_URL": base, "CIURMA_TOKEN": "tok-stop",
               "CIURMA_AUTONOMOUS": "1", "CIURMA_MAX_CONTINUES": "3"}
        with open(f"/tmp/ciurma-stop-count-{sid}", "w") as f:
            f.write("3")
        r = run_stop(stop_stdin(sid), env)
        assert r.returncode == 0 and r.stdout == ""   # no block at the cap
        assert "continue-cap" in r.stderr             # stderr note for the human
        assert counter_value(sid) == "3"              # not incremented past the cap

        # One below the cap still blocks (boundary check).
        with open(f"/tmp/ciurma-stop-count-{sid}", "w") as f:
            f.write("2")
        r = run_stop(stop_stdin(sid), env)
        assert json.loads(r.stdout)["decision"] == "block"
        assert counter_value(sid) == "3"


def test_stop_hook_nonnumeric_max_continues_falls_back_to_default(tmp_path, stop_sid):
    # A typo'd cap must not silently disable it: non-integer CIURMA_MAX_CONTINUES
    # falls back to 20 (bash `[ -ge ]` with a non-integer errors and evaluates
    # false, which would otherwise block forever).
    sid = stop_sid()
    with hub_server(tmp_path / "stop.db", token="tok-stop") as (base, hdrs):
        seed_open_tasks(base, hdrs, 1)
        env = {"CIURMA_URL": base, "CIURMA_TOKEN": "tok-stop",
               "CIURMA_AUTONOMOUS": "1", "CIURMA_MAX_CONTINUES": "twenty"}
        # At the default cap (20): stop must be allowed despite the bad var.
        with open(f"/tmp/ciurma-stop-count-{sid}", "w") as f:
            f.write("20")
        r = run_stop(stop_stdin(sid), env)
        assert r.returncode == 0 and r.stdout == ""
        assert "continue-cap" in r.stderr
        # Below the default cap it still blocks normally.
        with open(f"/tmp/ciurma-stop-count-{sid}", "w") as f:
            f.write("5")
        r = run_stop(stop_stdin(sid), env)
        assert json.loads(r.stdout)["decision"] == "block"


def test_stop_hook_unwritable_counter_fails_open(tmp_path, stop_sid):
    # If the continue counter cannot be persisted, the cap could never trip:
    # the hook must fail OPEN (allow the stop), not block forever. Simulate an
    # unwritable counter by squatting a directory on its path.
    sid = stop_sid()
    counter = f"/tmp/ciurma-stop-count-{sid}"
    os.mkdir(counter)  # `echo > dir` fails
    try:
        with hub_server(tmp_path / "stop.db", token="tok-stop") as (base, hdrs):
            seed_open_tasks(base, hdrs, 1)
            env = {"CIURMA_URL": base, "CIURMA_TOKEN": "tok-stop", "CIURMA_AUTONOMOUS": "1"}
            r = run_stop(stop_stdin(sid), env)
            assert r.returncode == 0 and r.stdout == ""  # stop allowed, no block JSON
    finally:
        os.rmdir(counter)


# --- 2. stop hook input handling -----------------------------------------------------

def test_stop_hook_malformed_or_unusable_stdin_fails_open(tmp_path, stop_sid):
    with hub_server(tmp_path / "stop.db", token="tok-stop") as (base, hdrs):
        seed_open_tasks(base, hdrs, 1)
        env = {"CIURMA_URL": base, "CIURMA_TOKEN": "tok-stop", "CIURMA_AUTONOMOUS": "1"}
        for bad in ("not json at all", "", "{}",
                    json.dumps({"session_id": "../../etc/passwd"})):  # charset guard
            r = run_stop(bad, env)
            assert r.returncode == 0 and r.stdout == "", f"stdin={bad!r}: {r.stdout!r}"


def test_stop_hook_stop_hook_active_not_special_cased(tmp_path, stop_sid):
    # The script documents that it does NOT key on stop_hook_active (the hooks
    # docs dropped it); the per-session continue-cap is the only re-entry guard.
    # So a re-entrant invocation under the cap still blocks...
    sid = stop_sid()
    with hub_server(tmp_path / "stop.db", token="tok-stop") as (base, hdrs):
        seed_open_tasks(base, hdrs, 1)
        env = {"CIURMA_URL": base, "CIURMA_TOKEN": "tok-stop", "CIURMA_AUTONOMOUS": "1"}
        r = run_stop(stop_stdin(sid, stop_hook_active=True), env)
        assert json.loads(r.stdout)["decision"] == "block"
        # ...and the cap still bounds it even when the field is present.
        with open(f"/tmp/ciurma-stop-count-{sid}", "w") as f:
            f.write("20")
        r = run_stop(stop_stdin(sid, stop_hook_active=True), env)
        assert r.returncode == 0 and r.stdout == "" and "continue-cap" in r.stderr


# --- 3. run-worker loop (stubbed claude, real hub) -----------------------------------

STUB_CLAUDE = """#!/usr/bin/env bash
# Test stub for `claude`: log argv + the env the worker promised, then
# optionally mark one open task done straight in ciurma.db (WAL allows it).
{
  printf 'INVOKE\\n'
  for a in "$@"; do printf 'ARGV:%s\\n' "$a"; done
  printf 'ENV_CIURMA_AUTONOMOUS:%s\\n' "${CIURMA_AUTONOMOUS:-unset}"
} >> "$STUB_LOG"
if [ -n "${STUB_DB:-}" ]; then "$STUB_PY" "$STUB_HELPER"; fi
# fds redirected so an orphaned sleep can't hold the worker's output pipes open
[ -n "${STUB_SLEEP:-}" ] && sleep "$STUB_SLEEP" </dev/null >/dev/null 2>&1
exit "${STUB_EXIT:-0}"
"""

STUB_HELPER = """\
import os, sqlite3
con = sqlite3.connect(os.environ["STUB_DB"])
con.execute("UPDATE tasks SET state='done', updated_at=datetime('now')"
            " WHERE id=(SELECT id FROM tasks WHERE state='open' ORDER BY id LIMIT 1)")
con.commit()
con.close()
"""


def make_stub_claude(tmp_path, log_path, complete_db=None):
    """Prepend a stub `claude` to PATH; returns the env additions."""
    bindir = tmp_path / "stub-bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "claude"
    stub.write_text(STUB_CLAUDE)
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    helper = bindir / "complete_one.py"
    helper.write_text(STUB_HELPER)
    env = {"PATH": f"{bindir}:{os.environ['PATH']}",
           "STUB_LOG": str(log_path), "STUB_PY": sys.executable,
           "STUB_HELPER": str(helper)}
    if complete_db:
        env["STUB_DB"] = str(complete_db)
    return env


def run_worker(env_extra, args=(), timeout=60):
    return subprocess.run(["bash", WORKER, *args], env=clean_env(env_extra),
                          capture_output=True, text=True, timeout=timeout)


def parse_stub_log(log_path):
    """-> list of {'argv': [...], 'autonomous': str} per invocation."""
    invocations = []
    if not os.path.exists(log_path):
        return invocations
    with open(log_path) as f:
        for line in f:
            line = line.rstrip("\n")
            if line == "INVOKE":
                invocations.append({"argv": [], "autonomous": None})
            elif line.startswith("ARGV:"):
                invocations[-1]["argv"].append(line[5:])
            elif line.startswith("ENV_CIURMA_AUTONOMOUS:"):
                invocations[-1]["autonomous"] = line.split(":", 1)[1]
    return invocations


def test_worker_preflight_missing_env(tmp_path):
    log = tmp_path / "stub.log"
    stub_env = make_stub_claude(tmp_path, log)
    # No CIURMA_URL / CIURMA_TOKEN at all -> refuse to start, name what's missing.
    r = run_worker(stub_env)
    assert r.returncode == 1
    assert "CIURMA_URL" in r.stderr and "CIURMA_TOKEN" in r.stderr
    assert "preflight failed" in r.stderr
    # Unknown argument -> usage error, distinct exit code.
    r = run_worker({**stub_env, "CIURMA_URL": "http://x", "CIURMA_TOKEN": "t"}, args=("--bogus",))
    assert r.returncode == 2 and "unknown arg" in r.stderr
    assert parse_stub_log(log) == []  # claude never ran


def test_worker_preflight_unreachable_hub(tmp_path):
    from test_m0 import _free_port
    log = tmp_path / "stub.log"
    stub_env = make_stub_claude(tmp_path, log)
    env = {**stub_env, "CIURMA_URL": f"http://127.0.0.1:{_free_port()}",
           "CIURMA_TOKEN": "tok", "CIURMA_SESSION_NAME": "m2worker"}
    r = run_worker(env)
    assert r.returncode == 1 and "unreachable" in r.stderr
    assert parse_stub_log(log) == []


def test_worker_drains_board_then_exits(tmp_path):
    db_path = tmp_path / "worker.db"
    log = tmp_path / "stub.log"
    with hub_server(db_path, token="tok-w") as (base, hdrs):
        tids = seed_open_tasks(base, hdrs, 2)
        env = {**make_stub_claude(tmp_path, log, complete_db=db_path),
               "CIURMA_URL": base, "CIURMA_TOKEN": "tok-w", "CIURMA_SESSION_NAME": "m2worker"}
        r = run_worker(env)
        assert r.returncode == 0, r.stderr
        assert "board empty" in r.stdout

        runs = parse_stub_log(log)
        assert len(runs) == 2  # one invocation per task, then a clean exit
        for inv in runs:
            assert inv["autonomous"] == "1"          # CIURMA_AUTONOMOUS=1 in claude's env
            assert "-p" in inv["argv"]
            prompt = inv["argv"][inv["argv"].index("-p") + 1]
            assert "m2worker" in prompt              # kickoff prompt names the session
            assert "claim" in prompt and "open task" in prompt
            assert "complete" in prompt
            i = inv["argv"].index("--permission-mode")
            assert inv["argv"][i + 1] == "acceptEdits"  # the default mode

        # Both tasks really ended up done on the hub.
        import httpx
        assert httpx.get(f"{base}/tasks?state=open", headers=hdrs).json()["tasks"] == []
        done = httpx.get(f"{base}/tasks?state=done", headers=hdrs).json()["tasks"]
        assert sorted(t["id"] for t in done) == sorted(tids)


def test_worker_respects_max_runs_when_board_never_drains(tmp_path):
    log = tmp_path / "stub.log"
    with hub_server(tmp_path / "worker.db", token="tok-w") as (base, hdrs):
        seed_open_tasks(base, hdrs, 1)
        env = {**make_stub_claude(tmp_path, log),  # stub completes nothing
               "CIURMA_URL": base, "CIURMA_TOKEN": "tok-w",
               "CIURMA_SESSION_NAME": "m2worker", "CIURMA_MAX_RUNS": "2"}
        r = run_worker(env)
        # Cap reached with work left is NOT success: distinct exit 3 so a
        # supervisor can tell "drained" (0) from "gave up with work remaining".
        assert r.returncode == 3, r.stderr
        assert "CIURMA_MAX_RUNS=2 reached" in r.stdout
        assert len(parse_stub_log(log)) == 2  # exactly MAX_RUNS invocations, no spin


def test_worker_rejects_nonnumeric_caps(tmp_path):
    # A typo'd cap must not silently unbound the loop: refuse to start.
    log = tmp_path / "stub.log"
    stub_env = make_stub_claude(tmp_path, log)
    base_env = {**stub_env, "CIURMA_URL": "http://127.0.0.1:1", "CIURMA_TOKEN": "t"}
    r = run_worker({**base_env, "CIURMA_MAX_RUNS": "1O"})  # letter O
    assert r.returncode == 1 and "CIURMA_MAX_RUNS" in r.stderr
    r = run_worker({**base_env, "CIURMA_MAX_RUN_SECONDS": "20 "})
    assert r.returncode == 1 and "CIURMA_MAX_RUN_SECONDS" in r.stderr
    assert parse_stub_log(log) == []  # claude never ran


def test_worker_watchdog_kills_hung_run(tmp_path):
    # A claude child that hangs must be wall-clock-bounded by the watchdog.
    log = tmp_path / "stub.log"
    with hub_server(tmp_path / "worker.db", token="tok-w") as (base, hdrs):
        seed_open_tasks(base, hdrs, 1)
        env = {**make_stub_claude(tmp_path, log), "STUB_SLEEP": "60",
               "CIURMA_URL": base, "CIURMA_TOKEN": "tok-w",
               "CIURMA_SESSION_NAME": "m2worker",
               "CIURMA_MAX_RUNS": "1", "CIURMA_MAX_RUN_SECONDS": "5"}
        r = run_worker(env, timeout=45)  # << the stub's 60s sleep
        assert "CIURMA_MAX_RUN_SECONDS=5" in r.stderr      # watchdog fired
        assert r.returncode == 3                          # then run-cap with work left
        assert len(parse_stub_log(log)) == 1


def test_worker_aborts_after_consecutive_failures(tmp_path):
    # A crash-looping child must not burn the whole run budget: abort after 3
    # consecutive nonzero exits, with a distinct exit code.
    log = tmp_path / "stub.log"
    with hub_server(tmp_path / "worker.db", token="tok-w") as (base, hdrs):
        seed_open_tasks(base, hdrs, 1)
        env = {**make_stub_claude(tmp_path, log), "STUB_EXIT": "1",
               "CIURMA_URL": base, "CIURMA_TOKEN": "tok-w",
               "CIURMA_SESSION_NAME": "m2worker", "CIURMA_MAX_RUNS": "10"}
        r = run_worker(env)
        assert r.returncode == 4, r.stderr
        assert "consecutive failed runs" in r.stdout
        assert len(parse_stub_log(log)) == 3  # not all 10 runs


def test_worker_forwards_permission_mode_and_extra_args(tmp_path):
    db_path = tmp_path / "worker.db"
    log = tmp_path / "stub.log"
    with hub_server(db_path, token="tok-w") as (base, hdrs):
        seed_open_tasks(base, hdrs, 1)
        env = {**make_stub_claude(tmp_path, log, complete_db=db_path),
               "CIURMA_URL": base, "CIURMA_TOKEN": "tok-w", "CIURMA_SESSION_NAME": "m2worker"}
        r = run_worker(env, args=("--permission-mode", "plan", "--", "--model", "opus"))
        assert r.returncode == 0, r.stderr
        (inv,) = parse_stub_log(log)
        i = inv["argv"].index("--permission-mode")
        assert inv["argv"][i + 1] == "plan"
        assert inv["argv"][-2:] == ["--model", "opus"]  # args after -- reach claude


def test_worker_bypass_permissions_prints_loud_warning(tmp_path):
    db_path = tmp_path / "worker.db"
    log = tmp_path / "stub.log"
    with hub_server(db_path, token="tok-w") as (base, hdrs):
        seed_open_tasks(base, hdrs, 1)
        env = {**make_stub_claude(tmp_path, log, complete_db=db_path),
               "CIURMA_URL": base, "CIURMA_TOKEN": "tok-w", "CIURMA_SESSION_NAME": "m2worker"}
        r = run_worker(env, args=("--permission-mode", "bypassPermissions"))
        assert r.returncode == 0
        assert "WARNING" in r.stderr and "NO approval gate" in r.stderr


def test_m2_scripts_syntax_and_interrupt_trap():
    for script in (STOP_HOOK, WORKER):
        subprocess.run(["bash", "-n", script], check=True)
    src = open(WORKER).read()
    assert "trap cleanup INT TERM" in src  # Ctrl-C kills the claude child
    assert "kill" in src
