#!/usr/bin/env bash
# Ciurma Stop hook — autonomous mode (M2, PRD section 9.3). Wire under "Stop"
# in .claude/settings.json (Stop hooks take no matcher). Inert unless
# CIURMA_AUTONOMOUS=1. While open tasks remain it emits
# {"decision":"block","reason":"..."} on stdout (exit 0), which per the hooks
# docs prevents Claude from stopping. FAIL OPEN here means ALLOW THE STOP
# (exit 0, no output) — the opposite rationale of the lock hook: an
# unreachable hub must never keep a paid session running unattended.
# Re-entry guard: the hooks docs (fetched 2026-06-11) no longer document a
# stop_hook_active input field; the per-session continue-cap below bounds
# hook-driven continuations regardless of whether that field is present.
set -u

# This plugin installs at USER level: only act in repos that opted in via a
# checked-in `.ciurma` marker at the project root (see session_start_brief.sh).
[ -n "${CLAUDE_PROJECT_DIR:-}" ] && [ -e "${CLAUDE_PROJECT_DIR%/}/.ciurma" ] || exit 0

[ "${CIURMA_AUTONOMOUS:-0}" = "1" ] || exit 0
[ -n "${CIURMA_URL:-}" ] && [ -n "${CIURMA_TOKEN:-}" ] || exit 0
command -v jq >/dev/null 2>&1 && command -v curl >/dev/null 2>&1 || exit 0

input=$(cat 2>/dev/null) || exit 0
session_id=$(printf '%s' "$input" | jq -r '.session_id // empty' 2>/dev/null) || exit 0
case "$session_id" in (''|*[!A-Za-z0-9._-]*) exit 0 ;; esac  # need a sane counter key

# Hard continue-cap: this hook can keep a session burning money overnight,
# so never block the stop more than CIURMA_MAX_CONTINUES times per session.
# A non-integer cap must not silently disable it ([ -ge ] errors evaluate
# false in bash), so fall back to the default.
max="${CIURMA_MAX_CONTINUES:-20}"
case "$max" in (''|*[!0-9]*) max=20 ;; esac
counter="/tmp/ciurma-stop-count-${session_id}"
count=$(cat "$counter" 2>/dev/null) || count=0
case "$count" in (''|*[!0-9]*) count=0 ;; esac
if [ "$count" -ge "$max" ]; then
  echo "Ciurma: continue-cap hit ($count blocks >= CIURMA_MAX_CONTINUES=$max) — allowing stop." >&2
  exit 0
fi

tasks=$(curl -sSf --max-time 2 -H "Authorization: Bearer $CIURMA_TOKEN" \
  "$CIURMA_URL/tasks?state=open" 2>/dev/null) || exit 0
n=$(printf '%s' "$tasks" | jq -r '.tasks | length' 2>/dev/null) || exit 0
case "$n" in (''|*[!0-9]*) exit 0 ;; esac
if [ "$n" -eq 0 ]; then rm -f "$counter"; exit 0; fi      # board drained: clean stop

# Build the blocking JSON before touching the counter, so a parse failure
# stays a clean fail-open.
out=$(printf '%s' "$tasks" | jq -c '
  {decision: "block",
   reason: ("The Ciurma board still has \(.tasks | length) open task(s): "
     + ([.tasks | sort_by(-(.priority // 0))[] | "\(.id) \"\(.title)\""] | join(", "))
     + ". Claim the next one — highest priority first, only if every depends_on task is done — execute it per the Ciurma protocol (injected in the session-start brief), complete_task it, then keep going until the board is empty. If no open task is claimable for you (unsatisfied depends_on, or a task you already released after repeated failures), state why and stop — do not re-claim a task you released.")}' \
  2>/dev/null) || exit 0
[ -n "$out" ] || exit 0
# If the counter cannot be persisted (full/unwritable /tmp) the cap could
# never trip — that MUST fail open (allow the stop), not block forever.
echo $((count + 1)) > "$counter" 2>/dev/null || exit 0
printf '%s\n' "$out"
exit 0
