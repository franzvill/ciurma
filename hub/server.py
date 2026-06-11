"""Ciurma hub — MCP coordination hub for Claude Code sessions (M0+M1 surface).
Uniform envelope: {"ok": true, ...} / {"ok": false, "code", "message", ...};
task ids are opaque strings everywhere — never parsed."""
import json, os, re, secrets, sys, uuid  # noqa: E401

from fastmcp import FastMCP
from starlette.middleware import Middleware  # signed-off exception: ARCHITECTURE.md §3.2

from hub import db

mcp = FastMCP("ciurma")
TASK_STATES = ("open", "claimed", "done", "archived")
LEASE = f"+{db.TASK_LEASE_MIN} minutes"
_TS = ("created_at", "updated_at", "lease_expires_at", "last_seen", "read_at")


# --- envelope & shared helpers (tools AND plain-HTTP routes reuse these) ------

def ok(**f) -> dict: return {"ok": True, **f}  # noqa: E704

def err(code: str, message: str, **c) -> dict:  # noqa: E704
    return {"ok": False, "code": code, "message": message, **c}

def iso(r: dict | None) -> dict | None:
    """SQLite datetime('now') is UTC but 'YYYY-MM-DD HH:MM:SS'; emit ISO-8601."""
    for k in _TS if r else ():
        if isinstance(r.get(k), str):
            r[k] = r[k].replace(" ", "T") + "Z"
    return r

def task_out(t: dict | None) -> dict | None:
    """Tool responses carry real arrays/bools/ISO-8601, not SQLite's stored shapes."""
    if t is None:
        return None
    t["files_hint"] = json.loads(t["files_hint"] or "[]")
    t["depends_on"] = json.loads(t["depends_on"] or "[]")
    t["verified"] = None if t.get("verified") is None else bool(t["verified"])
    return iso(t)

def me(con, session_id):
    return db.row(con, "SELECT id, name FROM sessions WHERE id=?", (session_id,))

def unknown(session_id) -> dict:
    return err("UNKNOWN_SESSION", f"no session {session_id!r}; call register_session first")

def not_owner(con, session_id, task_id) -> dict:
    """Guarded-UPDATE miss: unknown session, missing task, or lost ownership/lease."""
    if me(con, session_id) is None:
        return unknown(session_id)
    t = db.row(con, "SELECT state FROM tasks WHERE id=?", (task_id,))
    return err("NOT_FOUND", f"no task {task_id!r}") if t is None else err(
        "NOT_OWNER", f"task {task_id} is '{t['state']}' and not claimed by you — your lease"
        " may have expired; re-read the board and re-claim before continuing")

def owned_update(con, session_id, task_id, set_sql, args=()) -> dict | None:
    """Owner-guarded task UPDATE (rowcount-checked); error envelope, or None on success."""
    cur = con.execute(f"UPDATE tasks SET {set_sql}, updated_at=datetime('now')"
                      " WHERE id=? AND state='claimed' AND owner_session_id=?",
                      (*args, task_id, session_id))
    return None if cur.rowcount else not_owner(con, session_id, task_id)

def fetch_task(con, task_id):
    return task_out(db.row(con, "SELECT * FROM tasks WHERE id=?", (task_id,)))

def tasks_q(con, state=None) -> list[dict]:
    w, p = ("state=?", (state,)) if state else ("state != 'archived'", ())
    return [task_out(t) for t in db.rows(
        con, f"SELECT * FROM tasks WHERE {w} ORDER BY priority DESC, id", p)]

def locks_q(con) -> list[dict]:
    """Contract shape for list_locks and GET /locks: path_prefix, session_name, task_id."""
    return db.rows(con, "SELECT l.path_prefix, s.name AS session_name, l.task_id FROM"
                        " file_locks l JOIN sessions s ON s.id=l.session_id ORDER BY 1")

def locks_of(con, session_id) -> list[str]:
    return [r["path_prefix"] for r in db.rows(
        con, "SELECT path_prefix FROM file_locks WHERE session_id=? ORDER BY 1", (session_id,))]

def unread_count(con, name) -> int:
    return con.execute("SELECT COUNT(*) FROM messages WHERE to_session=? AND read_at IS NULL",
                       (name,)).fetchone()[0]

def add_note(con, task_id, session_id, note) -> None:
    con.execute("INSERT INTO progress (task_id, session_id, note, created_at)"
                " VALUES (?, ?, ?, datetime('now'))", (task_id, session_id, note))

def norm(p: str) -> str:
    """Repo-relative lock prefix (§3.5): collapse //, drop '.' segments, strip trailing /;
    absolute or '..'-containing paths normalize to '' (rejected as BAD_INPUT by claim_files)."""
    segs = [s for s in re.sub(r"/{2,}", "/", p.strip()).split("/") if s not in (".", "")]
    return "" if p.strip().startswith("/") or ".." in segs else "/".join(segs)

def conflicts(a: str, b: str) -> bool:
    """Prefix overlap at a path-segment boundary (§3.5): src/auth2 ≠ src/auth."""
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


@mcp.tool
def register_session(name: str, machine: str, capabilities: list[str] | None = None) -> dict:
    """Register this session with the hub; idempotent on (name, machine): re-registering
    returns the same session_id. Bundles board, peers (with locks), and unread count."""
    if not name.strip() or not machine.strip():
        return err("BAD_INPUT", "name and machine are required")
    with db.tx() as con:
        r = con.execute(
            """INSERT INTO sessions (id, name, machine, capabilities, status, last_seen, created_at)
               VALUES (?, ?, ?, ?, 'active', datetime('now'), datetime('now'))
               ON CONFLICT(name, machine) DO UPDATE SET status='active',
                 last_seen=datetime('now'), capabilities=excluded.capabilities RETURNING id""",
            (str(uuid.uuid4()), name, machine, json.dumps(capabilities or []))).fetchone()
        peers = [iso(p) | {"locks": locks_of(con, p["id"]),
                           "capabilities": json.loads(p["capabilities"] or "[]")} for p in db.rows(
            con, "SELECT id, name, machine, capabilities, status, last_seen FROM sessions"
                 " WHERE id != ? AND status='active' ORDER BY name", (r["id"],))]
        return ok(session_id=r["id"], board=tasks_q(con), peers=peers,
                  unread_messages=unread_count(con, name))

@mcp.tool
def heartbeat(session_id: str) -> dict:
    """Refresh last_seen (avoids going stale); cheap poll: unread + open-task counts."""
    with db.tx() as con:
        if (r := con.execute("UPDATE sessions SET status='active', last_seen=datetime('now')"
                             " WHERE id=? RETURNING name", (session_id,)).fetchone()) is None:
            return unknown(session_id)
        return ok(unread_messages=unread_count(con, r["name"]), open_tasks=con.execute(
            "SELECT COUNT(*) FROM tasks WHERE state='open'").fetchone()[0])

@mcp.tool
def get_peer_activity() -> dict:
    """Every session's status, current claimed task, file locks, and last progress note."""
    with db.tx() as con:
        sessions = db.rows(con, """SELECT s.id, s.name, s.machine, s.capabilities, s.status,
                                          s.last_seen, t.id AS _tid, t.title AS _ttitle FROM sessions s
                                   LEFT JOIN tasks t ON t.owner_session_id=s.id AND t.state='claimed'
                                   ORDER BY s.name, s.machine""")
        for s in sessions:
            tid, title = s.pop("_tid"), s.pop("_ttitle")
            s["current_task"] = {"task_id": tid, "title": title} if tid else None
            s["capabilities"], s["locks"] = json.loads(s["capabilities"] or "[]"), locks_of(con, s["id"])
            s["last_progress"] = iso(db.row(
                con, "SELECT task_id, note, created_at FROM progress"
                     " WHERE session_id=? ORDER BY id DESC LIMIT 1", (s["id"],)))
            iso(s)
        return ok(sessions=sessions)

@mcp.tool
def create_task(title: str, description: str, files_hint: list[str] | None = None,
                priority: int = 0, depends_on: list[str] | None = None) -> dict:
    """Add an open task. files_hint is advisory only (never auto-locks); depends_on must exist."""
    if not title.strip() or not description.strip():
        return err("BAD_INPUT", "title and description are required")
    with db.tx() as con:
        deps = depends_on or []
        missing = [d for d in deps if db.row(con, "SELECT id FROM tasks WHERE id=?", (d,)) is None]
        if missing:
            return err("BAD_INPUT", f"unknown depends_on task ids: {missing}", missing=missing)
        n = con.execute("UPDATE meta SET v = v + 1 WHERE k='task_seq' RETURNING v").fetchone()[0]
        con.execute(
            "INSERT INTO tasks (id, title, description, files_hint, priority, depends_on, state,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,'open',datetime('now'),datetime('now'))",
            (f"T-{n:03d}", title, description, json.dumps(files_hint or []),
             priority, json.dumps(deps)))
        return ok(task=fetch_task(con, f"T-{n:03d}"))

@mcp.tool
def list_tasks(state: str | None = None) -> dict:
    """List the board: all non-archived tasks, or filter by state (open|claimed|done|archived)."""
    if state is not None and state not in TASK_STATES:
        return err("BAD_INPUT", f"state must be one of {TASK_STATES}")
    with db.tx() as con:
        return ok(tasks=tasks_q(con, state))

@mcp.tool
def claim_task(session_id: str, task_id: str) -> dict:
    """Atomically claim an open task — one claimed task per session at a time (ALREADY_CLAIMED
    if not open or you hold another; DEPENDS_UNSATISFIED if any depends_on task is not done).
    Sets a work lease; keep it alive or the task reopens."""
    with db.tx() as con:
        if me(con, session_id) is None:
            return unknown(session_id)
        if (t := db.row(con, "SELECT * FROM tasks WHERE id=?", (task_id,))) is None:
            return err("NOT_FOUND", f"no task {task_id!r}")
        if (h := db.row(con, "SELECT id FROM tasks WHERE owner_session_id=? AND state='claimed'",
                        (session_id,))) and h["id"] != task_id:
            return err("ALREADY_CLAIMED", f"you already hold claimed task {h['id']} — complete"
                       " or release it before claiming another", current_task_id=h["id"])
        unmet = [d for d in json.loads(t["depends_on"] or "[]")
                 if (dep := db.row(con, "SELECT state FROM tasks WHERE id=?", (d,))) is None
                 or dep["state"] != "done"]
        if unmet:
            return err("DEPENDS_UNSATISFIED",
                       f"task {task_id} depends on unfinished tasks: {unmet}", unmet=unmet)
        if con.execute("UPDATE tasks SET state='claimed', owner_session_id=?,"
                       " lease_expires_at=datetime('now', ?), updated_at=datetime('now')"
                       " WHERE id=? AND state='open'", (session_id, LEASE, task_id)).rowcount == 0:
            owner = db.row(con, "SELECT s.name FROM tasks t LEFT JOIN sessions s"
                                " ON s.id=t.owner_session_id WHERE t.id=?", (task_id,))
            return err("ALREADY_CLAIMED", f"task {task_id} is '{t['state']}', not open",
                       state=t["state"], owner=owner["name"] if owner else None)
        return ok(task=fetch_task(con, task_id))

@mcp.tool
def complete_task(session_id: str, task_id: str, summary: str, branch: str,
                  verified: bool | None = None, verification_note: str | None = None) -> dict:
    """Mark your claimed task done. summary and branch are what your peer reviews;
    verified/verification_note are advisory test-run attestations. Drops the task's locks."""
    if not summary.strip() or not branch.strip():
        return err("BAD_INPUT", "summary and branch are required")
    with db.tx() as con:
        if (e := owned_update(con, session_id, task_id,
                              "state='done', lease_expires_at=NULL, summary=?, branch=?,"
                              " verified=?, verification_note=?",
                              (summary, branch, None if verified is None else int(verified),
                               verification_note))):
            return e
        con.execute("DELETE FROM file_locks WHERE task_id=?", (task_id,))
        return ok(task=fetch_task(con, task_id))

@mcp.tool
def update_progress(session_id: str, task_id: str, note: str) -> dict:
    """Append a progress note to your claimed task; implicitly renews lease and heartbeat."""
    if not note.strip():
        return err("BAD_INPUT", "note is required")
    with db.tx() as con:
        if (e := owned_update(con, session_id, task_id,
                              "lease_expires_at=datetime('now', ?)", (LEASE,))):
            return e
        add_note(con, task_id, session_id, note)
        con.execute("UPDATE sessions SET status='active', last_seen=datetime('now')"
                    " WHERE id=?", (session_id,))
        return ok(task=fetch_task(con, task_id))

@mcp.tool
def renew_lease(session_id: str, task_id: str) -> dict:
    """Extend the lease on your claimed task ("still working, nothing to report yet")."""
    with db.tx() as con:
        if (e := owned_update(con, session_id, task_id,
                              "lease_expires_at=datetime('now', ?)", (LEASE,))):
            return e
        return ok(task=fetch_task(con, task_id))

@mcp.tool
def release_task(session_id: str, task_id: str, reason: str | None = None) -> dict:
    """Reopen your claimed task: owner cleared, locks dropped, notes retained; reason noted."""
    with db.tx() as con:
        if (e := owned_update(con, session_id, task_id,
                              "state='open', owner_session_id=NULL, lease_expires_at=NULL")):
            return e
        con.execute("DELETE FROM file_locks WHERE task_id=?", (task_id,))
        if reason and reason.strip():
            add_note(con, task_id, session_id, f"released: {reason}")
        return ok(task=fetch_task(con, task_id))

@mcp.tool
def claim_files(session_id: str, paths: list[str]) -> dict:
    """Claim advisory locks on path prefixes, all-or-nothing, tied to your claimed task
    (NOT_OWNER if you hold none). Prefixes conflict at path-segment boundaries; on conflict
    nothing is locked and the owner's name and current task are returned."""
    wanted = sorted({norm(p) for p in paths or []})
    if not wanted or "" in wanted:
        return err("BAD_INPUT", "paths must be non-empty repo-relative path prefixes"
                                " (no absolute paths, no '.'/'..' segments)")
    with db.tx() as con:
        if me(con, session_id) is None:
            return unknown(session_id)
        if (mine := db.row(con, "SELECT id FROM tasks WHERE owner_session_id=? AND"
                                " state='claimed'", (session_id,))) is None:  # one claim/session
            return err("NOT_OWNER", "file locks are tied to your current claimed task —"
                                    " claim a task before claiming files")
        held = db.rows(con, "SELECT l.path_prefix, l.session_id, l.task_id, s.name"
                            " FROM file_locks l JOIN sessions s ON s.id=l.session_id")
        for p in wanted:  # check ALL prefixes before inserting ANY (all-or-nothing)
            h = next((h for h in held if h["session_id"] != session_id
                      and conflicts(p, h["path_prefix"])), None)
            if h:
                return err("LOCKED", f"{p!r} conflicts with {h['path_prefix']!r} held by"
                           f" {h['name']} for {h['task_id']} — message them or pick other work",
                           path_prefix=h["path_prefix"], owner=h["name"],
                           owner_task=fetch_task(con, h["task_id"]))
        already = {h["path_prefix"] for h in held if h["session_id"] == session_id}
        con.executemany("INSERT INTO file_locks (path_prefix, session_id, task_id, created_at)"
                        " VALUES (?, ?, ?, datetime('now'))",
                        [(p, session_id, mine["id"]) for p in wanted if p not in already])
        return ok(task_id=mine["id"], locks=locks_of(con, session_id))

@mcp.tool
def release_files(session_id: str, paths: list[str] | None = None) -> dict:
    """Release your file locks: the listed path prefixes, or all you hold if omitted."""
    with db.tx() as con:
        if me(con, session_id) is None:
            return unknown(session_id)
        sql, args = "DELETE FROM file_locks WHERE session_id=?", [session_id]
        if paths:
            sql += f" AND path_prefix IN ({','.join('?' * len(paths))})"
            args += [norm(p) for p in paths]
        return ok(released=con.execute(sql, args).rowcount, locks=locks_of(con, session_id))

@mcp.tool
def list_locks() -> dict:
    """All active file locks, with each owner's session name and task."""
    with db.tx() as con:
        return ok(locks=locks_q(con))

@mcp.tool
def send_message(session_id: str, to: str, body: str) -> dict:
    """Message a session by name, or '*' to broadcast one copy per active peer at send time."""
    if not body.strip():
        return err("BAD_INPUT", "body is required")
    with db.tx() as con:
        if (s := me(con, session_id)) is None:
            return unknown(session_id)
        if to == "*":
            names = [r["name"] for r in db.rows(con, "SELECT DISTINCT name FROM sessions"
                     " WHERE status='active' AND name != ?", (s["name"],))]
        elif db.row(con, "SELECT id FROM sessions WHERE name=?", (to,)) is None:
            return err("NOT_FOUND", f"no session named {to!r}")
        else:
            names = [to]
        con.executemany("INSERT INTO messages (from_session, to_session, body, created_at)"
                        " VALUES (?, ?, ?, datetime('now'))", [(session_id, n, body) for n in names])
        return ok(delivered=len(names), recipients=names)

@mcp.tool
def read_inbox(session_id: str, unread_only: bool = True) -> dict:
    """Read your messages (unread by default) and mark them read, in the same transaction."""
    with db.tx() as con:
        if (s := me(con, session_id)) is None:
            return unknown(session_id)
        msgs = [iso(m) for m in db.rows(con,
                "SELECT m.id, f.name AS sender, m.body, m.read_at, m.created_at FROM messages m"
                " JOIN sessions f ON f.id=m.from_session WHERE m.to_session=?"
                + (" AND m.read_at IS NULL" if unread_only else "") + " ORDER BY m.id",
                (s["name"],))]
        con.execute("UPDATE messages SET read_at=datetime('now')"
                    " WHERE to_session=? AND read_at IS NULL", (s["name"],))
        return ok(messages=msgs)


# --- plain-HTTP hook routes (§4.2), auth middleware, entrypoint ----------------

def json_asgi(payload: dict, status: int = 200):
    """Minimal ASGI JSON responder — keeps starlette Responses un-imported (§3.2)."""
    async def asgi(scope, receive, send):
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": json.dumps(payload).encode()})
    return asgi

@mcp.custom_route("/locks", methods=["GET"])
async def http_locks(request):
    return json_asgi(list_locks())

@mcp.custom_route("/tasks", methods=["GET"])
async def http_tasks(request):
    out = list_tasks(request.query_params.get("state"))
    return json_asgi(out, 200 if out["ok"] else 400)

class BearerAuth:
    """Pure-ASGI middleware over the WHOLE app (/mcp + custom routes): require CIURMA_TOKEN (NG3)."""

    def __init__(self, app, token: str):
        self.app, self.expected = app, f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            # Compare raw bytes: decoding arbitrary header bytes pre-auth could raise → 500.
            sent = next((v for k, v in scope["headers"] if k == b"authorization"), b"")
            if not secrets.compare_digest(sent, self.expected):
                deny = json_asgi(err("UNAUTHORIZED", "missing or invalid bearer token"), 401)
                return await deny(scope, receive, send)
        await self.app(scope, receive, send)

def main() -> None:
    token = os.environ.get("CIURMA_TOKEN")
    if not token:
        sys.exit("ciurma-hub: CIURMA_TOKEN environment variable is required")
    db.init_db()
    mcp.run(transport="http", host="0.0.0.0", port=int(os.environ.get("CIURMA_PORT", "8787")),
            middleware=[Middleware(BearerAuth, token=token)])

if __name__ == "__main__":
    main()
