# Ciurma — Technical Architecture

**Status:** v0.1 draft — companion to `PRD.md` (which remains the requirements source of truth)
**Date:** 2026-06-11

This document turns the PRD into buildable decisions. Where the PRD left questions open (§14), this doc takes a position and records the rationale.

---

## 1. Decisions on the PRD's open questions

### Q1 — Language: **Python + FastMCP** ✅

- The PRD already recommends it for iteration speed.
- The v2 target (LAD-A2A, sibling repo `~/Projects/LAD-A2A`) is Python 3.10+ / FastAPI / pydantic. Staying in-ecosystem means the v2 backend swap reuses the same process model, validation layer, and eventually the LAD reference client/server code directly.
- FastMCP serves streamable HTTP natively (`mcp.run(transport="http")`), which is exactly what Claude Code's `.mcp.json` `"type": "http"` servers speak.
- `sqlite3` is stdlib. Total dependency footprint: `fastmcp` (or the official `mcp` SDK — both expose the same decorator surface; pick whichever is current at M0 kickoff and pin it).
- Deploy story: `uvx ciurma-hub` (single package, single entry point, no install step for the host machine).

### Q2 — `complete_task` test gate: **optional `verified: bool` field, no enforcement in v1**

The hub never runs code (NG6), so it cannot verify tests itself. `complete_task` gains an optional `verified` boolean + free-text `verification_note`. The CLAUDE.md protocol instructs sessions to run the project's test suite before completing and report honestly. Enforcement (CI-as-verification) is explicitly a v2 feature (PRD §13) — don't build half of it now.

### Q3 — Review/merge: **cross-review, recorded but not enforced**

`complete_task` already records `branch`. The protocol section tells each human to review the *other* session's PRs. The hub stores nothing extra; git/GitHub is the review surface. Revisit after M1 dogfooding.

### Task ID format — `T-001` display, that's it (v1)

LAD-A2A/A2A use UUIDs, and a replicated v2 board can't mint sequential IDs without coordination. But v1 is a single-writer SQLite hub where sequential IDs are trivially safe, and human-readable IDs matter for the "two colleagues talking" UX. **Decision:** `T-001` style in v1; the v2 protocol spec (M4) will widen the `task_id` type to an opaque string, which `T-001` already satisfies. Nothing to do now except: never parse task IDs anywhere — treat them as opaque strings in all tool logic.

---

## 2. System overview

```
 Developer A's machine                      Developer B's machine
┌──────────────────────────┐              ┌──────────────────────────┐
│ Claude Code session       │              │ Claude Code session       │
│  ├ .mcp.json → ciurma (http)│              │  ├ .mcp.json → ciurma (http)│
│  ├ CLAUDE.md protocol     │              │  ├ CLAUDE.md protocol     │
│  └ hooks/                 │              │  └ hooks/                 │
│     ├ pre_edit_lock_check │              │     ├ pre_edit_lock_check │
│     ├ session_start_brief │              │     ├ session_start_brief │
│     └ stop_autonomous     │              │     └ stop_autonomous     │
└────────────┬─────────────┘              └────────────┬─────────────┘
             │   MCP over streamable HTTP (Tailscale)   │
             └──────────────────┬──────────────────────┘
                                ▼
                 ┌────────────────────────────┐
                 │ ciurma-hub (single process)   │
                 │  FastMCP app                │
                 │  ├ auth middleware (Bearer) │
                 │  ├ sweep-on-request         │
                 │  └ 15 @mcp.tool functions   │
                 │  SQLite, WAL mode           │
                 │  ciurma.db (one file)         │
                 └────────────────────────────┘

     Code never touches the hub. Branches flow through the
     ordinary git remote: ciurma/<session-name>/<task-id>.
```

Three deliverables, three directories:

| Path | Deliverable | LOC budget |
|---|---|---|
| `hub/` | the server (`server.py`, `db.py`, `schema.sql`) | ≤ 500 |
| `client/` | `.mcp.json` template, CLAUDE.md protocol section, `hooks/` scripts | ~150 (hooks are small shell/Python scripts) |
| `docs/` | this file, PRD, later the M4 protocol spec | — |

---

## 3. Server design

### 3.1 Process model

One process, one thread of meaning. FastMCP's HTTP transport runs on uvicorn/anyio; SQLite handles our concurrency. **No background threads, no schedulers** — the lease/session sweep runs at the top of every mutating request (PRD §8). With N ≤ 10 sessions heartbeating every few minutes, the sweep is a two-statement UPDATE that costs microseconds.

```python
# the only moving parts
mcp = FastMCP("ciurma")

@mcp.tool()
def claim_task(session_id: str, task_id: str) -> dict: ...
# ... 14 more tools

mcp.run(transport="http", host="0.0.0.0", port=8787)
```

### 3.2 Auth

Shared bearer token (NG3). Checked in one place — an ASGI/FastMCP middleware that compares `Authorization: Bearer <token>` against `CIURMA_TOKEN` from the environment and returns 401 otherwise. No users, no roles; the network boundary (Tailscale) is the real perimeter. `session_id` is identity for *attribution*, the token is identity for *admission*.

**Deliberate exception to "fastmcp + stdlib only":** wiring the middleware requires one import of `starlette.middleware.Middleware`, because the pinned fastmcp's public `run(transport="http", middleware=[...])` API takes exactly that type (its own alias lives in a private module). Starlette is a hard, version-resolved transitive dependency of the pinned fastmcp, so this is deterministic; it remains an undeclared-direct-import we accept knowingly. No other non-stdlib import is permitted.

### 3.3 Storage and concurrency — the load-bearing section

SQLite in WAL mode, one file (`ciurma.db`), `sqlite3` stdlib with `isolation_level=None` (explicit transaction control).

**Every operation — reads included — is one `BEGIN IMMEDIATE` transaction.** `BEGIN IMMEDIATE` takes the write lock up front, so two concurrent `claim_task` calls serialize at the database — no application-level locking needed. That single property delivers G2 (atomic claims).

**Amendment (M1 review):** an earlier draft ran the sweep only in *mutating* transactions and gave read tools a plain autocommit connection. That made the two hook routes (`GET /locks`, `GET /tasks`) — the exact enforcement path — serve expired leases until some unrelated mutation happened to sweep: a crashed peer's locks kept blocking edits via `pre_edit_lock_check.sh`. PRD §8 says the sweep runs "on any request", and that is now literal: read tools and hook routes use the same `tx()` (sweep first, then the SELECTs). At N ≤ 10 sessions the extra write-lock traffic is noise.

The claim itself is a guarded UPDATE, not a read-then-write:

```python
def claim_task(session_id, task_id):
    with tx(db):                                   # BEGIN IMMEDIATE
        sweep(db)                                  # expire stale leases/sessions
        cur = db.execute(
            """UPDATE tasks
               SET state='claimed', owner_session_id=?,
                   lease_expires_at=datetime('now', ?), updated_at=datetime('now')
               WHERE id=? AND state='open'""",
            (session_id, f"+{TASK_LEASE_MIN} minutes", task_id))
        if cur.rowcount == 0:
            return err("ALREADY_CLAIMED", owner_of(db, task_id))
        return ok(task(db, task_id))
```

`rowcount == 0` means someone else got there first (or the task doesn't exist / isn't open) — the distinction is resolved with one follow-up SELECT inside the same transaction. The same pattern (guarded UPDATE + rowcount check) implements lease renewal, release, and completion. `claim_files` is the one multi-row case: check all requested prefixes for conflicts, then insert all locks, all inside the one transaction — all-or-nothing for free.

**The sweep** (runs inside every mutating tool's transaction, before the operation):

```sql
-- 1. expired leases → task back to open, locks released, owner cleared
UPDATE tasks SET state='open', owner_session_id=NULL, lease_expires_at=NULL
 WHERE state='claimed' AND lease_expires_at < datetime('now');
DELETE FROM file_locks WHERE task_id NOT IN
  (SELECT id FROM tasks WHERE state='claimed');
-- 2. stale sessions (no heartbeat for HEARTBEAT_TTL) → marked stale
UPDATE sessions SET status='stale'
 WHERE status='active' AND last_seen < datetime('now', '-10 minutes');
```

The lock DELETE keys on **task** state, not session: an earlier draft deleted locks whose *session* held no claimed task, which leaked an expired task's locks for as long as its session held any other claim (and carried a NULL-in-`NOT IN` hazard via `owner_session_id`).

Progress notes are never deleted (PRD §7.2 — the next claimant inherits context).

### 3.4 Schema

Direct from PRD §8, with the few columns the decisions above add:

```sql
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE sessions (
  id            TEXT PRIMARY KEY,           -- uuid4
  name          TEXT NOT NULL,
  machine       TEXT NOT NULL,
  capabilities  TEXT,                        -- JSON array, opaque to the hub
  status        TEXT NOT NULL DEFAULT 'active',  -- active | stale
  last_seen     TEXT NOT NULL,
  created_at    TEXT NOT NULL,
  UNIQUE(name, machine)                      -- register_session idempotency key
);

CREATE TABLE tasks (
  id                TEXT PRIMARY KEY,        -- 'T-' || printf('%03d', n)
  title             TEXT NOT NULL,
  description       TEXT NOT NULL,
  files_hint        TEXT,                    -- JSON array of path prefixes
  priority          INTEGER NOT NULL DEFAULT 0,
  depends_on        TEXT,                    -- JSON array of task ids
  state             TEXT NOT NULL DEFAULT 'open',  -- open|claimed|done|archived
  owner_session_id  TEXT REFERENCES sessions(id),
  lease_expires_at  TEXT,
  branch            TEXT,
  summary           TEXT,
  verified          INTEGER,                 -- Q2: nullable bool, advisory
  verification_note TEXT,
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL
);

CREATE TABLE progress (
  id          INTEGER PRIMARY KEY,
  task_id     TEXT NOT NULL REFERENCES tasks(id),
  session_id  TEXT NOT NULL REFERENCES sessions(id),
  note        TEXT NOT NULL,
  created_at  TEXT NOT NULL
);

CREATE TABLE file_locks (
  id          INTEGER PRIMARY KEY,
  path_prefix TEXT NOT NULL,                 -- normalized: no leading ./, no trailing /
  session_id  TEXT NOT NULL REFERENCES sessions(id),
  task_id     TEXT NOT NULL REFERENCES tasks(id),
  created_at  TEXT NOT NULL
);

CREATE TABLE messages (
  id           INTEGER PRIMARY KEY,
  from_session TEXT NOT NULL REFERENCES sessions(id),
  to_session   TEXT NOT NULL,                -- session NAME or '*' (resolved at read)
  body         TEXT NOT NULL,
  read_at      TEXT,
  created_at   TEXT NOT NULL
);
```

Notes:
- Task IDs: `T-` + zero-padded counter from a one-row `meta` table (or `MAX(rowid)+1` inside the claim transaction). Opaque to all other logic (§1).
- Broadcast (`to_session='*'`) is stored once; `read_inbox` resolves it per-reader with a `message_reads(message_id, session_id)` companion table *only if* broadcasts turn out to be common — v1 ships the simpler model: broadcast inserts one row per active session at send time. Two colleagues = two rows. Cheap, queryable, done.

### 3.5 Lock semantics

Path-prefix locks (PRD §7.3). **Prefixes are repo-relative.** Normalization: collapse `//`, drop `.` segments, strip trailing `/`; absolute paths and `..` segments are rejected (`BAD_INPUT`) — accepting them would let `/src/auth` and `src/auth` coexist as "different" locks that never conflict at the hub and never match the project-relative paths the pre-edit hook compares against, silently disabling both layers of enforcement. Two prefixes **conflict** iff one is a path-prefix of the other at a path-segment boundary:

```python
def conflicts(a: str, b: str) -> bool:
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")
```

(`src/auth` vs `src/auth2` do **not** conflict; `src/auth` vs `src/auth/token.py` do.) No globs in v1 — the PRD mentions "glob overlap" but glob-vs-glob intersection is a rabbit hole; prefixes cover the real use case ("I'm working in this subtree") and the enforcement hook only ever asks "is this concrete path covered." Revisit with M1 data (PRD R2).

Lock lifecycle is entirely derivative of task state: locks are inserted by `claim_files`, and deleted by `release_files`, `complete_task`, `release_task`, and lease expiry (the sweep). A session can only hold locks while it owns a claimed task.

**One claimed task per session (M1 review).** `claim_task` rejects (`ALREADY_CLAIMED`, with `current_task_id`) while the caller already holds a different claimed task. Without this rule, "the session's current task" — which `claim_files` binds locks to — is ambiguous: `updated_at` ties at SQLite's 1-second resolution made the lock-owning task nondeterministic, and completing one task could silently delete locks the session believed belonged to the other. The PRD's core journey (claim → work → complete → claim next) is one-at-a-time anyway; this makes the invariant *every lock a session holds belongs to its single claimed task* structural.

### 3.6 Tool surface — implementation notes

All 15 tools from PRD §7. Uniform envelope: success `{ "ok": true, ... }`, failure `{ "ok": false, "code": "...", "message": "...", ...context }`. Error codes: `ALREADY_CLAIMED`, `LOCKED`, `NOT_FOUND`, `NOT_OWNER`, `UNKNOWN_SESSION`, `DEPENDS_UNSATISFIED`, `BAD_INPUT`.

| Tool | Notes beyond the PRD |
|---|---|
| `register_session` | Upsert on `(name, machine)`; re-registering returns the *same* `session_id` (idempotent reconnect after a crash). Response bundles board snapshot + peers + unread count so the SessionStart flow is one call. |
| `heartbeat` | Touches `last_seen`; also returns `{unread_messages: n, open_tasks: n}` so a cheap periodic call doubles as a notification poll. |
| `get_peer_activity` | One query with LEFT JOINs; includes each session's current task, locks, and last progress note. |
| `create_task` | Validates `depends_on` ids exist. `files_hint` is advisory metadata only — never auto-locks. |
| `claim_task` | Guarded UPDATE (§3.3). Additionally fails `DEPENDS_UNSATISFIED` if any `depends_on` task is not `done`. |
| `renew_lease` / `update_progress` | `update_progress` renews lease + heartbeat implicitly (PRD); `renew_lease` exists for "still thinking, nothing to report". Both fail `NOT_OWNER` if the lease was lost — **this is how a session discovers its lease expired**, so the error message must say exactly that and instruct it to re-claim. |
| `release_task` / `complete_task` | Owner-checked. Both drop the session's locks for that task. `complete_task` requires `summary` and `branch`; accepts optional `verified`/`verification_note`. |
| `claim_files` | All-or-nothing inside one transaction; on conflict returns the conflicting `path_prefix`, owner session *name*, and that owner's current task — everything the session needs to compose a useful `send_message`. Fails `NOT_OWNER` if the session holds no claimed task. |
| `release_files` / `list_locks` | Straightforward. |
| `send_message` / `read_inbox` | `to` addresses by session **name** (human-friendly), `'*'` broadcasts to all active sessions. `read_inbox` marks-as-read in the same transaction it reads. **Known v1 limitation:** the inbox is scoped by name, so two sessions registered with the *same name on different machines* share one inbox — the first reader consumes a message and the other never sees it (and neither receives the other's broadcasts). Per-session read receipts need the deferred `message_reads` table (§3.4); v1 instead requires names unique across machines (e.g. `franz-laptop` / `franz-desktop`), stated in the protocol section. |

### 3.7 Config

Environment variables only (no config file): `CIURMA_TOKEN` (required), `CIURMA_DB` (default `./ciurma.db`), `CIURMA_PORT` (default `8787`), `CIURMA_HEARTBEAT_TTL_MIN` (10), `CIURMA_TASK_LEASE_MIN` (60).

### 3.8 LOC budget sanity check

db helpers + tx/sweep ~80, schema bootstrap ~10, auth middleware ~15, error/envelope helpers ~25, 15 tools × ~20 avg ~300, entrypoint/config ~30 → **~460 LOC**. Tight but real; the discipline that keeps it under 500 is the uniform envelope helpers and the guarded-UPDATE pattern (no per-tool state machines).

---

## 4. Client integration

### 4.1 `.mcp.json` (checked into the consumer repo)

```json
{
  "mcpServers": {
    "ciurma": {
      "type": "http",
      "url": "http://ciurma.tailnet.local:8787/mcp",
      "headers": { "Authorization": "Bearer ${CIURMA_TOKEN}" }
    }
  }
}
```

Claude Code expands `${CIURMA_TOKEN}` from the developer's environment, so the token never lands in git. Each developer exports it once in their shell profile.

### 4.2 Hooks (in `client/hooks/`, wired via the consumer repo's `.claude/settings.json`)

Hooks talk to the hub over **plain HTTP against the same FastMCP tool endpoints** is not possible (MCP is a session protocol), so the hub additionally exposes **two read-only plain-HTTP convenience routes** for hooks: `GET /locks` and `GET /tasks?state=open` (FastMCP supports custom routes on the same app; same bearer token). This keeps hooks as dumb 20-line scripts with `curl` + `jq`, no MCP client needed. Budget: these two routes are inside the 500 LOC.

| Hook | Event / matcher | Behavior |
|---|---|---|
| `pre_edit_lock_check.sh` | `PreToolUse`, matcher `Edit\|Write\|MultiEdit\|NotebookEdit` | Reads target path from the tool input JSON on stdin, fetches `GET /locks`, and if the path is covered by a **peer's** lock, exits `2` with a stderr message naming the owner — Claude Code blocks the edit and the message lands in the model's context ("locked by `franz-laptop` for T-007; message them or pick other work"). Fails *open* if the hub is unreachable (advisory by design; solo-mode degradation per PRD §10). |
| `session_start_brief.sh` | `SessionStart` | Fetches open tasks + locks, prints a one-screen board summary to stdout → injected into context. Reminds the session to `register_session`. |
| `stop_autonomous.sh` | `Stop` | Only active when `CIURMA_AUTONOMOUS=1`. Fetches `GET /tasks?state=open`; if non-empty, emits `{"decision": "block", "reason": "Open tasks remain on the ciurma board: … Claim the next one and continue. If no open task is claimable for you, state why and stop."}`. Blocking is hard-capped at `CIURMA_MAX_CONTINUES` per session (non-integer values fall back to the default), and the hook fails *open* — allows the stop — on any hub error **or if the continue counter can't be written**: an unbounded paid session is the failure mode this cap exists to prevent. Default off (M2 feature; humans steer in v1). |

### 4.3 CLAUDE.md protocol section

Shipped as a copy-paste block (`client/CLAUDE-section.md`) implementing PRD §9.2 verbatim, plus the additions from this doc: the lease-loss recovery rule ("if any tool returns `NOT_OWNER`, your lease expired — re-read the board before continuing"), the 30–90 min task-sizing guideline (R3), and the test-before-complete convention (Q2).

### 4.4 Plugin packaging

The recommended install path is a Claude Code **plugin** (`plugin/ciurma/`) served from a local **marketplace** (`.claude-plugin/marketplace.json` at the repo root, plugin source `./plugin/ciurma`). The plugin bundles the same three pieces 4.1–4.3 deliver manually:

- `.mcp.json` — the `ciurma` HTTP MCP server, `url` `${CIURMA_URL:-http://ciurma.tailnet.local:8787}/mcp` (documented `${VAR:-default}` expansion), bearer header from `${CIURMA_TOKEN}`.
- `hooks/hooks.json` + `scripts/` — self-contained copies of the three hooks in 4.2, referenced via `${CLAUDE_PLUGIN_ROOT}/scripts/`. The plugin's `session_start_brief.sh` additionally appends a ~15-line protocol digest (condensed from `client/CLAUDE-section.md`) after the board brief, replacing the CLAUDE.md copy-paste step; it stays fully silent when the hub is unreachable.
- `commands/` — `/ciurma:board`, `/ciurma:start`, `/ciurma:task`, `/ciurma:done`.

**Per-repo opt-in (`.ciurma` marker).** The plugin installs at user level, so its hooks fire in every project on the machine — but the board and lock table are scoped to a single repository (lock prefixes are repo-relative with no repo field; one hub per coordinated repo). All three plugin hook scripts therefore exit immediately unless `${CLAUDE_PROJECT_DIR}/.ciurma` exists — a checked-in marker file that opts a repo into coordination. Without the gate, unrelated repos would receive the protocol injection at session start and a peer's lock on a generic prefix like `src` would block edits machine-wide. The manually-vendored hooks in `client/hooks/` carry no gate: wiring them in a consumer repo's own `.claude/settings.json` *is* the opt-in.

Install: `claude plugin marketplace add /path/to/ciurma` then `claude plugin install ciurma@ciurma`. Users still export `CIURMA_URL`, `CIURMA_TOKEN`, `CIURMA_SESSION_NAME` (e.g. in the `env` block of `~/.claude/settings.json`) — the `${CIURMA_URL:-…}` default applies only to the MCP connection, never to the hooks — and check a `.ciurma` marker into each coordinated repo. `client/` remains the manual-setup path and home of `run-worker.sh`.

---

## 5. Failure modes

| Failure | Behavior |
|---|---|
| Hub down | MCP tool calls fail → session degrades to normal solo Claude Code (PRD §10). Hooks fail open. No data loss: board state is the SQLite file, untouched. |
| Session crash / closed laptop | No heartbeat → session marked stale at next sweep; lease expires after `TASK_LEASE` → task reopens, locks release, progress notes retained. Work survives on the git branch. |
| Hub restart | SQLite *is* the state; WAL guarantees the last committed transaction. Sessions reconnect via idempotent `register_session` and get the same `session_id`. |
| Two sessions claim simultaneously | Serialized by `BEGIN IMMEDIATE`; loser gets `ALREADY_CLAIMED` with the winner's name. |
| Session ignores protocol (R1) | The two invariants that matter — don't edit locked files, don't lose claims — are enforced by the PreToolUse hook and the server respectively. Everything else (progress cadence, branch naming) is advisory and self-correcting via peer visibility. |
| Clock skew between hub and clients | Irrelevant: **all timestamps are computed hub-side** (`datetime('now')` in SQL). Clients never send times. |

---

## 6. v2 compatibility constraints (what v1 must not break)

From the LAD-A2A reconnaissance (`~/Projects/LAD-A2A`: discovery + trust bootstrap over mDNS/well-known endpoints, deferring communication to A2A's JSON-RPC Task model):

1. **The tool surface is the protocol.** Tool names, parameters, and the `{ok, code, message}` envelope are the contract; the M4 spec extracts them transport-agnostically. Never let SQLite shapes leak into tool responses (e.g. return ISO-8601 strings, not SQLite datetime quirks; return arrays, not JSON-encoded strings).
2. **IDs are opaque strings everywhere** — `T-001` today, possibly UUIDs/DIDs in a replicated v2. Already covered (§1).
3. **`capabilities` on `register_session` stays an opaque JSON array.** It maps directly onto LAD-A2A's `capabilities_preview` and becomes the input to v2 contract-net bidding. The v1 hub stores and echoes it, nothing more.
4. **Sessions ≈ future agents.** `name + machine` is the v1 identity; v2 swaps in AgentCard URLs / DIDs. Keep identity resolution in one function so the swap is local.
5. **No hub-side ordering assumptions.** Don't build features that depend on the hub being the single source of monotonic time or sequence (beyond ID minting, which v2 replaces wholesale) — a replicated board can't promise either.

---

## 7. Build order (maps to PRD milestones)

| Step | Scope | Exit test |
|---|---|---|
| **M0** | `schema.sql`, db/tx/sweep helpers, auth, `register_session`, `heartbeat`, `create_task`, `list_tasks`, `claim_task`, `complete_task`, `get_peer_activity`; `.mcp.json` template; protocol section v1 | Two real Claude Code sessions (two terminals count — Persona B) divide a 4-task toy backlog with zero double-claims; kill one mid-task and watch the lease reopen it |
| **M1** | `claim_files`/`release_files`/`list_locks`, `send_message`/`read_inbox`, `update_progress`/`renew_lease`/`release_task`, the two plain-HTTP routes, `pre_edit_lock_check` + `session_start_brief` hooks | Hook demonstrably blocks an edit to a peer-locked path; hub's own backlog moves onto the hub (dogfood start) |
| **M2** | `stop_autonomous` hook, `CIURMA_AUTONOMOUS`, headless `claude -p` runner script | One headless worker drains a board overnight |
| **M3** | Read-only dashboard + `ciurma` CLI (separate package — **not** counted in the 500 LOC) | — |
| **M4** | Protocol spec extraction; LAD-A2A discovery prototype | — |

---

## 8. Risks specific to this architecture

| Risk | Mitigation |
|---|---|
| FastMCP streamable-HTTP + custom routes + auth middleware interactions are version-sensitive | Pin the dependency at M0; the surface we use is small (decorators, one middleware, two routes) |
| Hooks calling plain-HTTP routes duplicates a sliver of the tool surface | Both routes are thin SELECTs over the same queries the tools use — shared functions, no logic duplication |
| Broadcast-as-N-rows doesn't scale | It doesn't need to: v1 is N ≤ 10 (PRD §10); v2 replaces messaging transport anyway |
| `BEGIN IMMEDIATE` write serialization becomes a bottleneck | At N ≤ 10 sessions and human-paced operations, write volume is ~1 tx/sec worst case; SQLite handles thousands |
