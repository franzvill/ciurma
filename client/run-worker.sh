#!/usr/bin/env bash
# Ciurma headless worker (M2): drains the board by invoking `claude -p` once
# per task-batch, with CIURMA_AUTONOMOUS=1 exported so the Stop hook sustains
# each run through multiple tasks. Stops when the board is empty, the hub is
# unreachable, or CIURMA_MAX_RUNS iterations have completed.
#
# Usage: run-worker.sh [--permission-mode MODE] [-- <extra claude args...>]
#   MODE is passed straight to `claude --permission-mode` (default:
#   acceptEdits; valid: default|acceptEdits|plan|auto|dontAsk|bypassPermissions).
# Env: CIURMA_URL, CIURMA_TOKEN (required); CIURMA_SESSION_NAME (default
#   worker-$(hostname)); CIURMA_MAX_RUNS (default 10); CIURMA_MAX_RUN_SECONDS
#   (per-run wall-clock cap, default 3600, 0 disables); CIURMA_MAX_CONTINUES
#   (read by the Stop hook, default 20).
# Exit codes: 0 board drained; 1 preflight failed / hub unreachable;
#   2 usage error; 3 CIURMA_MAX_RUNS reached with open tasks left;
#   4 aborted after 3 consecutive failed claude runs.
set -u

PERMISSION_MODE="acceptEdits"
EXTRA_ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --permission-mode) PERMISSION_MODE="${2:?--permission-mode needs a value}"; shift 2 ;;
    --permission-mode=*) PERMISSION_MODE="${1#*=}"; shift ;;
    --) shift; EXTRA_ARGS=("$@"); break ;;
    *) echo "run-worker.sh: unknown arg '$1' (use --permission-mode MODE, or -- to forward args to claude)" >&2; exit 2 ;;
  esac
done

log() { printf '[%s] ciurma-worker: %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }

# ---- preflight -------------------------------------------------------------
fail=0
[ -n "${CIURMA_URL:-}" ]   || { echo "WARN: CIURMA_URL is not set" >&2; fail=1; }
[ -n "${CIURMA_TOKEN:-}" ] || { echo "WARN: CIURMA_TOKEN is not set" >&2; fail=1; }
command -v claude >/dev/null 2>&1 || { echo "WARN: 'claude' binary not found on PATH" >&2; fail=1; }
command -v jq >/dev/null 2>&1     || { echo "WARN: 'jq' not found on PATH" >&2; fail=1; }
command -v curl >/dev/null 2>&1   || { echo "WARN: 'curl' not found on PATH" >&2; fail=1; }
[ "$fail" -eq 0 ] || { echo "WARN: preflight failed; not starting" >&2; exit 1; }

export CIURMA_SESSION_NAME="${CIURMA_SESSION_NAME:-worker-$(hostname)}"
# The plugin's hooks (incl. the Stop hook that sustains a run across tasks)
# only act in repos with a checked-in `.ciurma` marker at the root. Warn but
# don't fail: manually-wired hooks (consumer repo settings) need no marker.
[ -e .ciurma ] || echo "WARN: no .ciurma marker in $(pwd) — if your hooks come from the ciurma plugin they will be inert here, so each run may stop after a single task" >&2
# Caps must be integers: a non-numeric value makes [ -ge ] silently false in
# bash, turning a bounded loop into an unbounded one. Refuse to start instead.
MAX_RUNS="${CIURMA_MAX_RUNS:-10}"
case "$MAX_RUNS" in (''|*[!0-9]*)
  echo "WARN: CIURMA_MAX_RUNS='$MAX_RUNS' is not a non-negative integer; not starting" >&2; exit 1 ;;
esac
MAX_RUN_SECONDS="${CIURMA_MAX_RUN_SECONDS:-3600}"   # 0 disables the per-run watchdog
case "$MAX_RUN_SECONDS" in (''|*[!0-9]*)
  echo "WARN: CIURMA_MAX_RUN_SECONDS='$MAX_RUN_SECONDS' is not a non-negative integer; not starting" >&2; exit 1 ;;
esac

board_count() {
  curl -sSf --max-time 2 -H "Authorization: Bearer $CIURMA_TOKEN" \
    "$CIURMA_URL/tasks?state=open" 2>/dev/null | jq -r '.tasks | length' 2>/dev/null
}

board_count_retry() {
  # Between runs, don't end an overnight drain on one dropped packet: up to
  # 3 samples ~5s apart before declaring the hub unreachable.
  for _attempt in 1 2 3; do
    _n=$(board_count)
    case "$_n" in (''|*[!0-9]*) [ "$_attempt" -lt 3 ] && sleep 5 ;;
                  (*) printf '%s' "$_n"; return 0 ;; esac
  done
  return 1
}

n=$(board_count) || n=""
case "$n" in (''|*[!0-9]*)
  echo "WARN: hub unreachable (GET $CIURMA_URL/tasks failed); not starting" >&2; exit 1 ;;
esac

skip=0
[ "$PERMISSION_MODE" = "bypassPermissions" ] && skip=1
for a in ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}; do
  [ "$a" = "--dangerously-skip-permissions" ] && skip=1
done
if [ "$skip" -eq 1 ]; then
  cat >&2 <<'EOF'
!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!
!! WARNING: permissions are SKIPPED (bypassPermissions). Claude will
!! run shell commands and edit files unattended with NO approval gate.
!! Only do this in a sandbox/VM you can afford to lose.
!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!
EOF
fi

PROMPT="Register with the hub as $CIURMA_SESSION_NAME, then claim the highest-priority open task whose depends_on are satisfied, execute it per the Ciurma protocol (from the session-start brief, or this repo's CLAUDE.md Ciurma section), complete it, and read your inbox. You are in autonomous mode: keep claiming and completing eligible open tasks until the board is empty or no open task is claimable for you — only then stop."

CHILD=""
WATCHDOG=""
cleanup() {
  trap - INT TERM
  [ -n "$WATCHDOG" ] && kill "$WATCHDOG" 2>/dev/null
  [ -n "$CHILD" ] && { log "interrupted — killing claude (pid $CHILD)"; kill "$CHILD" 2>/dev/null; }
  exit 130
}
trap cleanup INT TERM

run=0
consec_fail=0
while :; do
  n=$(board_count_retry) || n=""
  case "$n" in (''|*[!0-9]*) log "hub became unreachable (3 attempts); stopping"; exit 1 ;; esac
  if [ "$n" -eq 0 ]; then log "board empty — done after $run run(s)"; exit 0; fi
  if [ "$run" -ge "$MAX_RUNS" ]; then
    log "CIURMA_MAX_RUNS=$MAX_RUNS reached with $n open task(s) left; stopping (exit 3)"; exit 3
  fi
  run=$((run + 1))
  log "run $run/$MAX_RUNS start — board has $n open task(s), permission mode: $PERMISSION_MODE"
  CIURMA_AUTONOMOUS=1 claude -p "$PROMPT" --permission-mode "$PERMISSION_MODE" \
    ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"} &
  CHILD=$!
  if [ "$MAX_RUN_SECONDS" -gt 0 ]; then
    # Wall-clock watchdog: one hung claude must not stall the worker all
    # night. Poll in 5s steps so killing the watchdog leaves no long orphan;
    # the sleep's fds are detached so an orphan can't hold our pipes open.
    ( t=0
      while [ "$t" -lt "$MAX_RUN_SECONDS" ]; do
        sleep 5 </dev/null >/dev/null 2>&1; t=$((t + 5)); done
      echo "ciurma-worker: run $run exceeded CIURMA_MAX_RUN_SECONDS=$MAX_RUN_SECONDS — killing claude" >&2
      kill "$CHILD" 2>/dev/null ) &
    WATCHDOG=$!
  fi
  wait "$CHILD"; status=$?
  CHILD=""
  [ -n "$WATCHDOG" ] && { kill "$WATCHDOG" 2>/dev/null; wait "$WATCHDOG" 2>/dev/null; WATCHDOG=""; }
  log "run $run end — claude exited $status"
  if [ "$status" -ne 0 ]; then
    consec_fail=$((consec_fail + 1))
    if [ "$consec_fail" -ge 3 ]; then
      log "$consec_fail consecutive failed runs — aborting (exit 4)"; exit 4
    fi
    sleep 2   # brief backoff: don't re-invoke back-to-back after a crash
  else
    consec_fail=0
  fi
done
