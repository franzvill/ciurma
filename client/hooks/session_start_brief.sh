#!/usr/bin/env bash
# Ciurma SessionStart hook — inject a one-screen board summary into context.
# stdout is added to Claude's context at session start. FAIL SILENT (exit 0,
# no output) if the hub is unreachable or anything goes wrong: a down hub
# must never pollute or delay session start (PRD section 10).
set -u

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
EOF
exit 0
