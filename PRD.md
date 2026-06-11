# PRD — Claude Code Coordination Hub

**Codename:** Ciurma (working title)
**Version:** v0.1 DRAFT
**Author:** Francesco Villano
**Date:** 2026-06-11
**Status:** Draft for review

---

## 1. Problem statement

Two (or more) developers working on the same repository each run their own Claude Code session on their own machine. Today, splitting the work requires an external ticketing system and manual coordination: deciding who takes what, avoiding edits to the same files, and keeping each other informed of progress. This is slow, error-prone, and breaks flow.

There is no mechanism for two Claude Code sessions to see each other, divide a backlog autonomously, avoid file-level collisions, and exchange context ("I changed the API signature in `auth.ts`") in real time.

## 2. Vision

A lightweight coordination hub that any number of Claude Code sessions connect to via MCP. Sessions register, claim tasks atomically from a shared board, declare file locks, report progress, and message each other. Humans steer their own sessions; the hub guarantees that work never overlaps and context never silently diverges.

Long term, the same protocol scales from "me and my colleague" to an open network of worker nodes contributing to public open-source task boards — each node running under its owner's own account. The hub's tool interface is designed to survive a later swap from a centralized server to a peer-to-peer backend (LAD-A2A discovery + replicated board), so v1 decisions must not preclude v2 decentralization.

## 3. Goals (v1)

- G1. Two sessions on two PCs coordinate on one repository with zero ticketing tools.
- G2. Atomic task claiming — a task can never be claimed by two sessions.
- G3. File-level collision avoidance via advisory locks, optionally enforced by hooks.
- G4. Mutual visibility: each session can see what the other is doing at any moment.
- G5. Session-to-session messaging (direct inbox + broadcast).
- G6. Setup in under 15 minutes for a new participant (one `.mcp.json` entry + one CLAUDE.md section).
- G7. Entire server ≤ ~500 LOC, single process, single SQLite file, no external dependencies beyond stdlib + MCP SDK.

## 4. Non-goals (v1)

- NG1. Autonomous task decomposition (humans or a designated session create tasks).
- NG2. Multi-project / multi-tenant support (one hub instance = one project).
- NG3. Authentication beyond a shared bearer token (network security delegated to Tailscale/VPN).
- NG4. Peer-to-peer operation, discovery, bidding/negotiation (v2, see §13).
- NG5. Web dashboard (nice-to-have, M3).
- NG6. Merging code. Git remains the only channel for code; the hub never touches repository content.
- NG7. Sharing or pooling Anthropic account quotas. Every session runs under its own user's account.

## 5. Users and primary scenarios

**Persona A — Pair of colleagues (primary, v1).** Francesco and a colleague open Claude Code on their own machines. Both sessions register with the hub. One of them (or either) seeds the board with tasks. Each session claims a task, declares the files it will touch, works on its own git branch, marks the task done, reads its inbox, claims the next one.

**Persona B — Solo multi-machine (secondary).** One developer runs two sessions (e.g., desktop + laptop, or two terminal sessions on one machine) to parallelize a large refactor.

**Persona C — Open-source swarm node (v2+).** A headless worker daemon pointed at a public project board, consuming tasks under its owner's account.

### Core user journey (v1)

1. Developer starts Claude Code in the project repo. CLAUDE.md instructs the session to call `register_session` and `list_tasks` on start.
2. Session presents the board to the user, claims an agreed task via `claim_task`.
3. Before editing, session calls `claim_files` for the paths it will modify. If a path is locked by a peer, it either picks different work or messages the peer.
4. Session works on branch `ciurma/<session-name>/<task-id>`, calling `update_progress` at meaningful checkpoints.
5. On completion: push branch, `complete_task` with a summary and branch name, `read_inbox`, claim next task.
6. A Stop hook (optional, configurable) re-prompts the session to continue while unclaimed tasks remain.

## 6. Architecture

```
┌─────────────────┐         ┌─────────────────┐
│  Session A       │         │  Session B       │
│  Claude Code     │         │  Claude Code     │
│  + hooks         │         │  + hooks         │
└───────┬─────────┘         └───────┬─────────┘
        │  MCP (streamable HTTP)     │
        └───────────┬───────────────┘
                    ▼
        ┌──────────────────────┐
        │  Ciurma hub             │
        │  FastMCP / Node MCP   │
        │  SQLite (WAL mode)    │
        └──────────────────────┘

        Code flows separately through the shared git remote
        (one branch per session+task; merge via PR or fast-forward).
```

- **Server:** single process exposing MCP tools over streamable HTTP. Python (FastMCP) or TypeScript (official MCP SDK) — implementer's choice; Python+FastMCP recommended for speed of iteration.
- **Storage:** one SQLite database in WAL mode. All claim operations are single transactions → atomicity for free.
- **Network:** hub runs on one of the two PCs or a small VPS; sessions reach it over Tailscale (recommended) or LAN. TLS not required inside the tailnet.
- **Clients:** stock Claude Code. All client-side behavior is delivered through (a) `.mcp.json`, (b) a CLAUDE.md protocol section, (c) optional hooks.

## 7. Functional requirements — MCP tool surface

All tools return JSON. All mutating tools require `session_id` (issued at registration). Errors are structured: `{ ok: false, code, message }`.

### 7.1 Presence

| Tool | Parameters | Behavior |
|---|---|---|
| `register_session` | `name`, `machine`, `capabilities?` | Creates session, returns `session_id` + current board snapshot + active peers. Idempotent on `name+machine`. |
| `heartbeat` | `session_id` | Refreshes `last_seen`. Sessions with `last_seen` older than **HEARTBEAT_TTL (default 10 min)** are marked stale. |
| `get_peer_activity` | — | Returns all sessions: name, status (active/stale), current task, current file claims, last progress note, last_seen. |

### 7.2 Task board

| Tool | Parameters | Behavior |
|---|---|---|
| `create_task` | `title`, `description`, `files_hint?`, `priority?`, `depends_on?` | Adds task in state `open`. Returns task id (`T-001`...). |
| `list_tasks` | `state?` | Returns board, default all non-archived. |
| `claim_task` | `session_id`, `task_id` | Atomic. Fails with `ALREADY_CLAIMED` if not `open`. Sets state `claimed`, records owner and `lease_expires_at` = now + **TASK_LEASE (default 60 min)**. |
| `renew_lease` | `session_id`, `task_id` | Extends lease. `update_progress` renews implicitly. |
| `release_task` | `session_id`, `task_id`, `reason?` | Returns task to `open`, clears owner, preserves progress log. |
| `complete_task` | `session_id`, `task_id`, `summary`, `branch` | State → `done`. Summary and branch recorded for the peer/reviewer. |
| `update_progress` | `session_id`, `task_id`, `note` | Appends timestamped note; renews lease and heartbeat. |

**Lease semantics:** if a lease expires (crashed laptop, closed lid), the task transitions to `open` again and its file locks are released. Progress notes are retained so the next claimant inherits context. No work is ever silently lost — the branch still exists in git.

### 7.3 File locks (advisory)

| Tool | Parameters | Behavior |
|---|---|---|
| `claim_files` | `session_id`, `paths[]` | Atomic all-or-nothing. Fails with `LOCKED` + conflicting owner if any path (or glob overlap) is held by another active session. Locks are tied to the session's current task and released on complete/release/lease-expiry. |
| `release_files` | `session_id`, `paths[]?` | Releases listed paths or all held by session. |
| `list_locks` | — | All active locks with owners. |

Lock granularity is path-prefix based (`src/auth/` locks the subtree). Locks are advisory by default; **enforcement is optional** via a PreToolUse hook (§9).

### 7.4 Messaging

| Tool | Parameters | Behavior |
|---|---|---|
| `send_message` | `session_id`, `to` (session name or `*`), `body` | Appends to recipient inbox(es). |
| `read_inbox` | `session_id`, `unread_only?=true` | Returns and marks messages read. |

## 8. Data model (SQLite)

```sql
sessions(id, name, machine, capabilities, status, last_seen, created_at)
tasks(id, title, description, files_hint, priority, depends_on,
      state,            -- open | claimed | done | archived
      owner_session_id, lease_expires_at, branch, summary,
      created_at, updated_at)
progress(id, task_id, session_id, note, created_at)
file_locks(id, path_prefix, session_id, task_id, created_at)
messages(id, from_session, to_session, body, read_at, created_at)
```

All state transitions in single transactions. A periodic sweep (on any request, no background thread needed) expires stale leases and stale sessions.

## 9. Client integration

### 9.1 `.mcp.json` (per developer, checked into the repo)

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

### 9.2 CLAUDE.md protocol section (checked into the repo)

Defines the mandatory behavioral loop for any session in this repo:

1. On start: `register_session`, `read_inbox`, `get_peer_activity`, `list_tasks`; show the user a one-screen status.
2. Never edit files without holding the corresponding lock.
3. Work only on branch `ciurma/<session-name>/<task-id>`; never commit to main directly.
4. Call `update_progress` after each significant milestone (≥ every ~15 min of work).
5. Before claiming a task, check `depends_on` is satisfied.
6. On completion: push branch, `complete_task`, `read_inbox`, propose next claim to the user (or auto-claim in autonomous mode).
7. If blocked by a peer's lock: `send_message` to negotiate; do not wait silently.

### 9.3 Hooks (optional, recommended)

- **PreToolUse (Edit/Write):** script checks the target path against `list_locks`; blocks the edit with an explanatory message if a peer holds the lock. Turns advisory locks into enforced ones.
- **Stop:** in autonomous mode, queries `list_tasks(state=open)`; if non-empty and the user enabled `CIURMA_AUTONOMOUS=1`, blocks the stop and injects "claim and execute the next task." Default off — humans steer in v1.
- **SessionStart:** convenience hook to inject board status into context.

## 10. Non-functional requirements

- **Simplicity:** ≤ ~500 LOC server; one file deploy; `uvx ciurma-hub` or `npx ciurma-hub` to run.
- **Latency:** any tool call < 200 ms on LAN/tailnet.
- **Reliability:** hub restart must lose nothing (SQLite is the state). Sessions tolerate hub downtime gracefully — Claude Code degrades to normal solo mode.
- **Concurrency:** correct under simultaneous claims from N sessions (transaction-level guarantee, target N ≤ 10 in v1).
- **Auditability:** every state transition timestamped; the SQLite file is the full system history.
- **Privacy/security:** hub only ever sees task metadata, paths, and messages — never code. Bearer token + private network. No telemetry.

## 11. Success metrics

- M1. One full working day of two-session collaboration with **zero** task collisions and **zero** same-file merge conflicts.
- M2. Time from "we have a backlog" to "both sessions working" < 5 minutes.
- M3. ≥ 80% of tasks completed without either human manually relaying context between sessions.
- M4. New participant onboarded (third machine) in < 15 minutes.

## 12. Milestones

| Milestone | Scope | Target |
|---|---|---|
| **M0 — Walking skeleton** | Server with register/list/claim/complete + SQLite; manual test with two sessions; CLAUDE.md protocol v1 | Week 1 |
| **M1 — Locks & messaging** | File locks, inbox, progress log, lease expiry; PreToolUse enforcement hook | Week 2 |
| **M2 — Autonomy** | Stop-hook worker loop, `CIURMA_AUTONOMOUS` mode, headless runner script (`claude -p` loop) | Week 3–4 |
| **M3 — Comfort** | Read-only web dashboard of the board; `ciurma` CLI for humans (`ciurma board`, `ciurma tail`) | Later |
| **M4 — Mesh-ready** | Extract the tool surface into a transport-agnostic protocol spec; prototype LAD-A2A discovery backend | v2 |

Dogfooding plan: M1 onward, the hub's own backlog is managed on the hub (bootstrap: M0 is built solo).

## 13. v2 direction (informative, not committed)

The tool surface in §7 is the protocol. v2 replaces the centralized backend with: LAD-A2A for session discovery on LAN/tailnet; board replication between peers (CRDT or leader-per-task); contract-net style announce/bid/award replacing `claim_task` when nodes are heterogeneous. Public-network mode adds: sandboxed task execution profiles, CI-as-verification (a task is `done` only when tests pass), cross-review by a second node, and per-node reputation. Each node always operates under its owner's own Anthropic account.

## 14. Risks and open questions

| # | Risk / question | Mitigation / decision needed |
|---|---|---|
| R1 | Sessions ignore the CLAUDE.md protocol under long contexts | Hooks enforce the two critical invariants (locks, branch discipline); protocol re-injected via SessionStart hook |
| R2 | Lock granularity wrong (too coarse → blocking, too fine → conflicts) | Start with path-prefix; collect data in M1; consider git-diff-based overlap detection later |
| R3 | Task granularity wrong (tasks too big → long leases; too small → overhead) | Guideline in CLAUDE.md: 30–90 min tasks; revisit after M1 dogfooding |
| R4 | Cross-task semantic conflicts (both tasks touch the same API contract) | `depends_on` + `files_hint` at task creation; inbox notification convention for contract changes |
| Q1 | Python/FastMCP vs TypeScript? | Decide at M0 kickoff |
| Q2 | Should `complete_task` require a passing test run? | Optional flag in v1; default on in autonomous mode |
| Q3 | Who reviews/merges branches in v1? | Proposal: cross-review — each human reviews the other session's PRs |

---

*End of PRD v0.1 — feedback welcome before M0 kickoff.*
