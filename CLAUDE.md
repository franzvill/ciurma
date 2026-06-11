# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project status

**Pre-code.** This repo currently contains `PRD.md` (v0.1 draft, requirements source of truth) and `ARCHITECTURE.md` (technical design) for **Ciurma** — a coordination hub that lets multiple Claude Code sessions on different machines share a task board, claim tasks atomically, hold advisory file locks, and message each other over MCP. There are no build, test, or run commands yet. Read both documents before implementing anything; where they overlap, the PRD defines *what* and ARCHITECTURE.md defines *how*.

## What is being built

A single-process MCP server ("hub") exposing tools over streamable HTTP, backed by one SQLite file in WAL mode. Clients are stock Claude Code sessions configured via `.mcp.json` + a CLAUDE.md protocol section + optional hooks. Code never flows through the hub — git remains the only channel for code; the hub holds only task metadata, file paths, and messages.

Tool surface (PRD §7): `register_session`, `heartbeat`, `get_peer_activity` (presence); `create_task`, `list_tasks`, `claim_task`, `renew_lease`, `release_task`, `complete_task`, `update_progress` (board); `claim_files`, `release_files`, `list_locks` (locks); `send_message`, `read_inbox` (messaging).

## Hard constraints (from the PRD — do not violate)

- Server ≤ ~500 LOC, single process, single SQLite file; no dependencies beyond stdlib + the MCP SDK (G7, §10).
- All claim/state-transition operations are single SQLite transactions — atomicity is the core guarantee (G2). `claim_task` must fail with `ALREADY_CLAIMED` if the task is not `open`; `claim_files` is all-or-nothing and fails with `LOCKED`.
- No background threads: lease/session expiry runs as a sweep on any incoming request (§8).
- Errors are structured JSON: `{ ok: false, code, message }`. All mutating tools require `session_id`.
- The v1 tool surface is the future v2 protocol — design decisions must not preclude a later swap to a peer-to-peer backend (LAD-A2A discovery + replicated board, §13). The sibling repo `~/Projects/LAD-A2A` is the reference for that direction.
- Auth is a shared bearer token only; network security is delegated to Tailscale/VPN (NG3).
- The hub never merges code, never touches repository content (NG6), and never pools Anthropic account quotas (NG7).

## Key defaults

- `HEARTBEAT_TTL` = 10 min (sessions go stale); `TASK_LEASE` = 60 min (expired lease → task back to `open`, locks released, progress notes retained).
- Task IDs: `T-001`-style. Work branches: `ciurma/<session-name>/<task-id>`.
- File locks are path-prefix based (`src/auth/` locks the subtree) and advisory by default; enforcement is opt-in via a PreToolUse hook.

## Decided questions (rationale in ARCHITECTURE.md §1)

- Q1: **Python + FastMCP**, streamable HTTP, `sqlite3` stdlib; deploy via `uvx ciurma-hub`.
- Q2: `complete_task` takes optional `verified`/`verification_note` fields; no hub-side test enforcement in v1.
- Q3: cross-review between the two humans via ordinary git/GitHub; hub records `branch` only.
- Task IDs stay `T-001`-style but are treated as opaque strings everywhere (v2 may swap to UUIDs/DIDs).
- Locks are segment-boundary path-prefix matches, no globs in v1.
- Concurrency model: every mutation is one `BEGIN IMMEDIATE` SQLite transaction with a guarded-UPDATE + rowcount check; sweep runs inside each mutating transaction.
- Hooks use two read-only plain-HTTP routes (`GET /locks`, `GET /tasks`) on the same server, and fail open when the hub is unreachable.

## Milestones

M0 walking skeleton (register/list/claim/complete + SQLite) → M1 locks, messaging, lease expiry, enforcement hook → M2 autonomy (Stop-hook worker loop, `CIURMA_AUTONOMOUS`, headless `claude -p` runner) → M3 dashboard/CLI → M4 mesh-ready protocol spec. From M1 onward the hub's own backlog is dogfooded on the hub.

## Note on the two CLAUDE.md roles

This file guides development *of* Ciurma. The PRD (§9.2) also specifies a CLAUDE.md *protocol section* that consumer repos will check in to instruct their sessions how to use the hub (register on start, lock before edit, branch discipline, progress cadence). Keep them distinct — the protocol section is a deliverable of this project, not this file.

## When code lands

Update this file with the actual build/test/run commands and module layout as soon as M0 is implemented — the sections above describe intent, not an existing codebase.
