#!/usr/bin/env bash
# Ciurma PreToolUse hook — block edits to paths locked by a PEER session.
# Wire via .claude/settings.json, matcher "Edit|Write|MultiEdit|NotebookEdit".
# Exit 2 = block (stderr goes to Claude). Anything unexpected = FAIL OPEN (exit 0):
# locks are advisory; a down hub must never stop solo work (PRD section 10).
set -u

# This plugin installs at USER level, so this hook fires in every project on
# the machine — but the hub's lock table is scoped to ONE repo (prefixes are
# repo-relative, no repo field). Only act in repos that opted in via a
# checked-in `.ciurma` marker at the project root; otherwise a peer's lock on
# a generic prefix like `src` would block edits in unrelated repos.
[ -n "${CLAUDE_PROJECT_DIR:-}" ] && [ -e "${CLAUDE_PROJECT_DIR%/}/.ciurma" ] || exit 0

# Fail open if prerequisites are missing.
[ -n "${CIURMA_URL:-}" ] && [ -n "${CIURMA_TOKEN:-}" ] && [ -n "${CIURMA_SESSION_NAME:-}" ] || exit 0
command -v jq >/dev/null 2>&1 && command -v curl >/dev/null 2>&1 || exit 0

input=$(cat 2>/dev/null) || exit 0

# Target path: Edit/Write/MultiEdit use file_path; NotebookEdit uses notebook_path.
path=$(printf '%s' "$input" \
  | jq -r '.tool_input.file_path // .tool_input.notebook_path // empty' 2>/dev/null) || exit 0
[ -n "$path" ] || exit 0

# Normalize relative to the project root, matching hub lock normalization
# (no leading ./, no trailing /).
root="${CLAUDE_PROJECT_DIR:-}"
[ -n "$root" ] || exit 0
root="${root%/}"
case "$path" in
  "$root") exit 0 ;;                       # editing the root itself: not a file
  "$root"/*) path="${path#"$root"/}" ;;    # absolute path inside the project
  /*) exit 0 ;;                            # absolute path outside the project
esac
path="${path#./}"
path="${path%/}"
[ -n "$path" ] || exit 0

# Ask the hub for the live lock table; fail open on any curl error/timeout.
locks=$(curl -sSf --max-time 2 -H "Authorization: Bearer $CIURMA_TOKEN" \
  "$CIURMA_URL/locks" 2>/dev/null) || exit 0

# A peer lock covers the path iff its prefix equals the path or is a
# segment-boundary prefix of it (src/auth covers src/auth/token.py, not src/auth2).
conflict=$(printf '%s' "$locks" | jq -r --arg p "$path" --arg me "$CIURMA_SESSION_NAME" '
  .locks[]? | select(.session_name != $me)
  | .path_prefix as $pre
  | select($pre == $p or ($p | startswith($pre + "/")))
  | "\(.session_name)\t\(.task_id)\t\($pre)"' 2>/dev/null | head -n 1) || exit 0
[ -n "$conflict" ] || exit 0

IFS=$'	' read -r owner task prefix <<< "$conflict"
echo "Ciurma: '$path' is locked by session '$owner' (task $task, prefix '$prefix'). Do not edit it — use send_message to negotiate with '$owner', or pick other work." >&2
exit 2
