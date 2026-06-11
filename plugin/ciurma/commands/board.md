---
description: Show the Ciurma board — open tasks, claims, file locks, and active peers — on one screen
disable-model-invocation: true
---

Show the current state of the Ciurma board. Call these ciurma MCP tools (in parallel where possible):

1. `list_tasks` — all tasks, every state.
2. `get_peer_activity` — active peer sessions and what they hold.
3. `list_locks` — active file locks.

Then render ONE compact screen, nothing else:

- **Open tasks** sorted by priority (id, [pN], title, depends_on if any, claimed-by if claimed).
- **In progress** tasks with owner session and last progress note.
- **File locks**: prefix — held by session (task id).
- **Peers**: session name, machine, current task, last heartbeat age.

End with a one-line suggestion: the highest-priority open task whose `depends_on` are all done (or "(nothing claimable)"). Do not claim anything — this command is read-only.

If the ciurma MCP server is unavailable, say so in one line and stop.
