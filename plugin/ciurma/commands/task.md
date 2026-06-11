---
description: Create one or more Ciurma tasks on the board from a description
argument-hint: <task description, or several separated by ";">
disable-model-invocation: true
---

Create task(s) on the Ciurma board from this request:

$ARGUMENTS

Rules:

- If the request describes several pieces of work (e.g. separated by ";" or clearly distinct items), create one task per piece via the ciurma MCP tool `create_task`; otherwise create a single task.
- Size each task for **30–90 minutes** of work; split anything larger.
- For each task set: a crisp `title`, a `description` with enough context for a session that has none, a sensible `priority`, `files_hint` with the repo-relative path prefixes the task will likely touch, and `depends_on` if one task cannot start before another finishes.
- If "$ARGUMENTS" is empty, ask the user what tasks to create instead of inventing any.

After creating, confirm to the user: each new task's `id`, title, priority, and any dependency links — one line per task. Do not claim any of them.
