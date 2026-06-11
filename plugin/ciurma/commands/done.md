---
description: Complete the current Ciurma task — push the branch, complete_task, read inbox, propose next claim
disable-model-invocation: true
---

Finish the Ciurma task this session currently holds.

1. **Verify first.** Run the project's test suite (or otherwise verify the change). Be honest about the outcome.
2. **Push the branch.** Commit any remaining work on the task branch `ciurma/<session-name>/<task-id>` and push it. Never merge to main yourself.
3. Call the ciurma MCP tool `complete_task` with:
   - `summary` — what was done, concise but complete enough for a peer to review;
   - `branch` — the pushed branch name;
   - `verified` — `true` only if you actually ran the checks and they passed, plus a `verification_note` saying what was run.
   (This also releases your file locks.)
4. Call `read_inbox` and surface any messages.
5. Call `list_tasks` and propose the next claim: the highest-priority open task whose `depends_on` are all done. If `CIURMA_AUTONOMOUS=1`, claim it and keep working; otherwise ask the user before claiming.

If no task is currently held (`complete_task` returns NOT_OWNER or there is nothing claimed), say so and show the board instead. If tests failed, do not pretend: complete with `verified: false` and an explanatory note, or fix the failures first — ask the user if unsure.
