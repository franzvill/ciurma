---
description: Register this session with the Ciurma hub and show status plus a claim suggestion
argument-hint: [session-name]
disable-model-invocation: true
---

Join the Ciurma board as a coordinated session.

1. Determine the session name: use "$ARGUMENTS" if provided; otherwise use the `CIURMA_SESSION_NAME` environment variable (check with `echo "$CIURMA_SESSION_NAME"`); if neither is set, ask the user for one. The name must be unique across machines (e.g. `franz-laptop`, not `franz`) — it is also the messaging address.
2. Call the ciurma MCP tool `register_session` with that name and this machine's hostname. Note the returned `session_id` and board snapshot.
3. Call `read_inbox`, `get_peer_activity`, and `list_tasks`.

Then show a one-screen status:

- Your session identity (name, session_id, reconnected or new).
- Unread inbox messages, if any (sender, body).
- Active peers and what they are working on.
- Open tasks by priority.
- **Suggestion**: the highest-priority open task whose `depends_on` are all done, with a one-line "claim it?" proposal. Do not claim without the user's go-ahead.

From here on, follow the Ciurma protocol: claim before working, lock files (`claim_files`) before editing, work on branch `ciurma/<session-name>/<task-id>`, `update_progress` at least every ~15 minutes, one task at a time.

If the hub is unreachable, say so and continue in normal solo mode.
