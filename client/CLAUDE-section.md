# Ciurma coordination protocol (mandatory)

This repo is coordinated through the `ciurma` MCP server. Other Claude Code
sessions may be working here right now. Follow this loop exactly.

## On session start

1. Call `register_session` (name, machine). It returns your `session_id`,
   the board snapshot, and active peers — reuse the same name on the same
   machine to reconnect to your previous identity. Your name is also your
   messaging address: pick one that is **unique across machines** (e.g.
   `franz-laptop`, not `franz`) — two sessions sharing a name share one
   inbox, and whichever reads first consumes the message.
2. Call `read_inbox`, `get_peer_activity`, and `list_tasks`.
3. Show the user a one-screen status: peers, open tasks, your suggestion.

## Claiming work

- Before claiming, check the task's `depends_on`: claim only if every
  dependency is `done` (the hub also rejects with `DEPENDS_UNSATISFIED`).
- Claims are atomic and leased (default 60 min). `ALREADY_CLAIMED` means a
  peer won — pick another task, don't retry.
- **One task at a time:** the hub rejects a second claim while you hold
  one. Complete or release your current task before claiming the next.
- When creating tasks, size them for **30–90 minutes** of work and set
  `files_hint` with the path prefixes the task will touch.

## While working

- Work **only** on branch `ciurma/<session-name>/<task-id>`. Never commit to
  main directly.
- **Never edit a file without holding its lock.** Before touching any path,
  `claim_files` with the prefixes you'll work under (a prefix locks the
  subtree). Prefixes are **repo-relative** — `src/auth`, never absolute
  paths like `/Users/you/repo/src/auth` (the hub rejects those). A
  PreToolUse hook enforces this against peers' locks — but the rule
  applies even where the hook can't see.
- If `claim_files` fails with `LOCKED` (or the edit hook blocks you):
  `send_message` to the owning session to negotiate — do **not** wait
  silently or try to work around the lock. Pick other work meanwhile.
- Call `update_progress` after each significant milestone, at least every
  ~15 min — it also renews your lease and heartbeat. Use `renew_lease` only
  when still thinking with nothing to report.
- Release locks you no longer need (`release_files`) so peers aren't
  blocked on paths you've finished with.
- **Lease loss:** if any tool returns `NOT_OWNER`, your lease expired and
  the task may have been reclaimed. Stop, re-read the board
  (`list_tasks`, `get_peer_activity`), and re-claim before continuing.

## Completing

1. **Test before completing:** run the project's test suite (or otherwise
   verify the change). Report honestly via `complete_task`'s `verified`
   flag and `verification_note` — set `verified: true` only if you actually
   ran the checks and they passed.
2. Push the branch, then call `complete_task` with `summary` and `branch`
   (it also drops your file locks).
3. `read_inbox`, then check the board and propose the next claim to the
   user.
- To abandon a task instead: tell the user and call `release_task` with a
  reason — never just walk away. Progress notes are preserved for the next
  claimant, and your locks are released.

## Autonomous mode

When `CIURMA_AUTONOMOUS=1`: after completing a task and reading the inbox, do
**not** ask the user what to do next — claim the next eligible open task
(highest priority whose `depends_on` are all `done`) and keep working until
the board is empty. If a task blocks you more than 2 attempts (failing
tests, missing context, a peer's lock you can't negotiate away), call
`release_task` with a reason explaining what you tried, then try to stop.
Note: while open tasks remain, the Stop hook will re-block your stop (up to
`CIURMA_MAX_CONTINUES` times). When re-blocked after a release, do **not**
re-claim a task you released after repeated failures — pick a different
eligible task if one exists; otherwise state plainly why nothing is
claimable and attempt to stop again. The continue cap guarantees the
session ends; never spin on a task you cannot finish.

If the hub is unreachable, say so and continue in normal solo mode.
