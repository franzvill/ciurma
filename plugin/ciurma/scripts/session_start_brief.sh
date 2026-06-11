#!/usr/bin/env bash
# Ciurma SessionStart hook — inject a one-screen board summary into context.
# stdout is added to Claude's context at session start. FAIL SILENT (exit 0,
# no output) if the hub is unreachable or anything goes wrong: a down hub
# must never pollute or delay session start (PRD section 10).
set -u

# This plugin installs at USER level, so this hook fires in every project on
# the machine. Only repos that opt in — a checked-in `.ciurma` marker file at
# the project root — get the brief and protocol; everywhere else, stay silent.
[ -n "${CLAUDE_PROJECT_DIR:-}" ] && [ -e "${CLAUDE_PROJECT_DIR%/}/.ciurma" ] || exit 0

[ -n "${CIURMA_URL:-}" ] && [ -n "${CIURMA_TOKEN:-}" ] || exit 0
command -v jq >/dev/null 2>&1 && command -v curl >/dev/null 2>&1 || exit 0

fetch() {
  curl -sSf --max-time 2 -H "Authorization: Bearer $CIURMA_TOKEN" "$CIURMA_URL$1" 2>/dev/null
}

tasks=$(fetch "/tasks?state=open") || exit 0
locks=$(fetch "/locks") || exit 0

# Render both sections fully before printing anything, so a malformed
# response can't leave a half-printed brief in context.
task_lines=$(printf '%s' "$tasks" | jq -r '
  if (.tasks // []) | length == 0 then "  (none)"
  else .tasks | sort_by(-(.priority // 0))[]
       | "  \(.id)  [p\(.priority // 0)]  \(.title)"
  end' 2>/dev/null) || exit 0
lock_lines=$(printf '%s' "$locks" | jq -r '
  if (.locks // []) | length == 0 then "  (none)"
  else .locks[] | "  \(.path_prefix)  — held by \(.session_name) (\(.task_id))"
  end' 2>/dev/null) || exit 0

cat <<EOF
=== Ciurma board ===
Open tasks:
$task_lines
Active file locks:
$lock_lines
==================
Reminder: call register_session now (then read_inbox, get_peer_activity, list_tasks) before doing anything else.

=== Ciurma protocol (mandatory) ===
- Start: register_session (unique name per machine), then read_inbox, get_peer_activity, list_tasks.
- Claim before working: claims are atomic and leased; ALREADY_CLAIMED means a peer won — pick another task.
- One task at a time: complete or release_task before claiming the next. Claim only if every depends_on is done.
- Lock before edit: claim_files with repo-relative prefixes before touching any path; never edit without the lock.
- If LOCKED: send_message to the owner to negotiate — never wait silently or work around it.
- Work only on branch ciurma/<session-name>/<task-id>; never commit to main.
- Progress cadence: update_progress after each milestone, at least every ~15 min (renews lease + heartbeat).
- NOT_OWNER from any tool: lease expired — stop, re-read the board, re-claim before continuing.
- Complete: test first, push the branch, complete_task with summary + branch + honest verified flag.
- After complete: read_inbox, then check the board and propose the next claim.
===================================
EOF
exit 0
