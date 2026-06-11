# Ciurma client integration

## Install as a plugin (recommended)

The Claude Code plugin in `plugin/ciurma/` (at the repo root) bundles everything
below — the `ciurma` MCP server, all three hooks, and the `/ciurma:*` commands
(`/ciurma:start`, `/ciurma:board`, `/ciurma:task`, `/ciurma:done`) — with no
copy-paste. The plugin's SessionStart hook also injects a compact protocol
digest, so pasting `CLAUDE-section.md` into your `CLAUDE.md` is no longer
needed.

1. **Add the marketplace and install** (one time, per machine):

   ```sh
   claude plugin marketplace add /path/to/ciurma   # this repo's root
   claude plugin install ciurma@ciurma
   ```

   (Inside Claude Code the equivalents are `/plugin marketplace add` and
   `/plugin install ciurma@ciurma`.)

2. **Set the three env vars** in the `env` block of `~/.claude/settings.json`
   (or export them in your shell profile):

   ```json
   {
     "env": {
       "CIURMA_URL": "http://ciurma.tailnet.local:8787",
       "CIURMA_TOKEN": "<the shared bearer token for your hub>",
       "CIURMA_SESSION_NAME": "<unique-name-per-machine, e.g. franz-laptop>"
     }
   }
   ```

   `CIURMA_URL` is the hub base URL **without** the `/mcp` path (the plugin
   appends it). **All three variables are required for the hooks** — the
   `${CIURMA_URL:-…}` fallback to `http://ciurma.tailnet.local:8787` exists
   only in the plugin's MCP-server config; the three hook scripts silently
   no-op when `CIURMA_URL`, `CIURMA_TOKEN`, or (for the lock check)
   `CIURMA_SESSION_NAME` is unset. If you skip step 2 you get working MCP
   tools but no lock enforcement, no board brief, and an inert Stop hook.
   See the table under
   [Required environment variables](#required-environment-variables) for what
   each one does.

3. **Opt each coordinated repo in** by checking a `.ciurma` marker file into
   its root:

   ```sh
   touch /path/to/your/repo/.ciurma   # commit it
   ```

   The plugin installs at **user** level, so its hooks fire in *every*
   project on the machine — but they exit immediately unless the project
   root contains `.ciurma`. Without this gate, an unrelated repo would get
   the Ciurma protocol injected at session start, and a peer's lock on a
   generic prefix like `src` would block your edits there (the hub's lock
   table is repo-relative: **one hub serves exactly one repository**; run a
   separate hub per coordinated repo).

4. Restart Claude Code. `/ciurma:start` registers your session; in repos
   with the `.ciurma` marker, the board brief and protocol digest appear
   automatically at session start.

Autonomous mode's `run-worker.sh` is not part of the plugin — invoke it by
absolute path from this checkout, with the consumer repo as your working
directory, as described below.

## Manual setup (alternative)

If you'd rather not use the plugin (or want to vendor the files into a
consumer repo), wire everything by hand:

1. **Copy the template into the consumer repo** as `.mcp.json` at the repo root
   (or merge the `ciurma` entry into an existing `.mcp.json`):

   ```sh
   cp mcp.json.template /path/to/your/repo/.mcp.json
   ```

   `.mcp.json` is meant to be checked into the consumer repo — it contains no
   secrets. Claude Code expands `${CIURMA_TOKEN}` from your environment at
   connect time, so the token never lands in git.

2. **Export the token once in your shell profile** (`~/.zshrc` / `~/.bashrc`):

   ```sh
   export CIURMA_TOKEN="<the shared bearer token for your hub>"
   ```

   Restart your shell (or `source` the profile) before starting Claude Code.

3. **Hub URL convention.** The template points at
   `http://ciurma.tailnet.local:8787/mcp` — the hub host's Tailscale MagicDNS
   name, the default hub port `8787`, and the `/mcp` path. Edit the `url` to
   match wherever your hub actually runs (any host reachable over your
   tailnet or LAN works); keep the `/mcp` path. No TLS needed inside the
   tailnet.

4. **Paste the protocol section** from `CLAUDE-section.md` into the consumer
   repo's `CLAUDE.md`.

If the hub is unreachable, Claude Code degrades to normal solo operation —
nothing breaks, you just lose coordination.

## Hooks

Two shell hooks in `hooks/` turn the advisory protocol into enforced behavior:

- `pre_edit_lock_check.sh` (**PreToolUse**) — blocks Edit/Write/MultiEdit/
  NotebookEdit calls on any path covered by a **peer's** file lock, telling
  Claude who holds it and for which task. Fails *open* (allows the edit) if
  the hub is unreachable, env vars are missing, or input can't be parsed.
- `session_start_brief.sh` (**SessionStart**) — injects a one-screen board
  summary (open tasks + active locks) into context at session start, plus a
  reminder to `register_session`. Fails *silent* if the hub is unreachable.

Both need `curl` and `jq` on `PATH`, and must be executable (`chmod +x`).

### Required environment variables

Export these in your shell profile (alongside `CIURMA_TOKEN` from step 2):

| Variable | Meaning |
|---|---|
| `CIURMA_URL` | Hub base URL **without** the `/mcp` path, e.g. `http://ciurma.tailnet.local:8787`. The hooks call the plain-HTTP routes `GET $CIURMA_URL/locks` and `GET $CIURMA_URL/tasks`. |
| `CIURMA_TOKEN` | Same shared bearer token used by `.mcp.json`. |
| `CIURMA_SESSION_NAME` | The session name you pass to `register_session`. Used to tell **your own** locks apart from peers' — only peer locks block edits. |

(`CLAUDE_PROJECT_DIR` is set by Claude Code itself; the lock-check hook uses
it to normalize edit paths relative to the project root.)

### Wiring (consumer repo's `.claude/settings.json`)

Paste this `hooks` block (merge into an existing `"hooks"` key if present).
Adjust the paths to wherever the scripts live in your repo — the example
assumes they're vendored at `client/hooks/` under the project root:

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Edit|Write|MultiEdit|NotebookEdit",
        "hooks": [
          {
            "type": "command",
            "command": "${CLAUDE_PROJECT_DIR}/client/hooks/pre_edit_lock_check.sh",
            "timeout": 10
          }
        ]
      }
    ],
    "SessionStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "${CLAUDE_PROJECT_DIR}/client/hooks/session_start_brief.sh",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

Notes on the schema (per the Claude Code hooks docs): `matcher` on
`PreToolUse` is a regex over tool names; `SessionStart` takes no tool
matcher (omit it to run on every start). Exit code `2` from a `PreToolUse`
hook blocks the tool call and feeds stderr to Claude; a `SessionStart`
hook's stdout is added to Claude's context. `timeout` is in seconds.

## Autonomous mode (M2)

> **Cost warning.** Autonomous mode exists to keep a session working
> *without a human in the loop* — every continuation and every worker run
> spends real API/subscription quota. A runaway board (e.g. a task that can
> never complete) will burn money until a cap trips. **Start with a small
> board** (2–3 well-specified tasks), watch the first full drain, and only
> then leave it unattended. The caps below are the safety net, not the plan.
> Note the caps **multiply**: on a board that can never drain, the worst case
> is `CIURMA_MAX_RUNS` kickoffs × (1 + `CIURMA_MAX_CONTINUES`) continuations per
> run — up to 210 model conversations at the defaults. Lower both for a
> first unattended run.

Two pieces: a `Stop` hook that keeps an interactive-or-headless session
going while open tasks remain, and `run-worker.sh`, a headless `claude -p`
loop that drains a board.

### Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `CIURMA_AUTONOMOUS` | unset | The Stop hook is completely inert unless this is exactly `1`. `run-worker.sh` exports it for its child `claude` runs. |
| `CIURMA_MAX_CONTINUES` | `20` | Per-session hard cap on how many times the Stop hook may block a stop. Tracked in `/tmp/ciurma-stop-count-<session_id>`; reset automatically when the board is seen empty (delete the file to reset manually). When exceeded, the hook lets the session stop and notes it on stderr. A non-integer value falls back to `20` (it must never silently disable the cap). |
| `CIURMA_MAX_RUNS` | `10` | Max `claude -p` invocations per `run-worker.sh` execution. Must be a non-negative integer — the worker refuses to start otherwise. |
| `CIURMA_MAX_RUN_SECONDS` | `3600` | Per-run wall-clock cap: a watchdog kills the `claude` child after this many seconds so one hung run can't stall the worker all night (the killed run counts as failed). `0` disables. Must be a non-negative integer — the worker refuses to start otherwise. |

### Stop hook (`hooks/stop_autonomous.sh`)

When `CIURMA_AUTONOMOUS=1`, the hook fetches `GET $CIURMA_URL/tasks?state=open`
on every stop. If tasks remain it prints
`{"decision": "block", "reason": "..."}` — per the hooks docs, a Stop hook
that exits `0` with `decision: "block"` prevents Claude from stopping, and
`reason` (the open task list + "claim the next one" instructions) is fed
back to Claude. The reason also carries an escape clause: a session for
which no open task is claimable (unsatisfied `depends_on`, or a task it
already released after repeated failures) is told to state why and stop
rather than re-claim — the continue cap bounds how many times such a stop
can be re-blocked. It **fails open** — allows the stop — on any hub
error/timeout, *and* when the continue counter cannot be written (a counter
that can't persist could never trip the cap), deliberately the *opposite*
direction of the lock hook: when in doubt, let the paid session end.

Wiring (merge into the same `"hooks"` block as above; per the docs, **Stop
hooks take no `matcher`** — it would be ignored):

```json
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "${CLAUDE_PROJECT_DIR}/client/hooks/stop_autonomous.sh",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

It is safe to wire this hook permanently — with `CIURMA_AUTONOMOUS` unset it
exits immediately with no output.

### Headless worker (`run-worker.sh`)

The script lives in this checkout (it is not installed by the plugin); run it
**from the consumer repo root** by absolute path, with
`CIURMA_URL`/`CIURMA_TOKEN` exported:

```sh
cd /path/to/consumer-repo
/path/to/ciurma/client/run-worker.sh                                  # default: acceptEdits
/path/to/ciurma/client/run-worker.sh --permission-mode default        # prompt-free CI? no — this will hang on prompts
/path/to/ciurma/client/run-worker.sh --permission-mode bypassPermissions   # loud warning; sandbox only
/path/to/ciurma/client/run-worker.sh -- --model claude-sonnet-4-5     # forward extra args to claude
```

If your hooks come from the plugin, the consumer repo also needs the
`.ciurma` marker (step 3 above) — otherwise the Stop hook is inert there and
each run may end after a single task (the worker warns about this).

Preflight checks `CIURMA_URL`/`CIURMA_TOKEN`, the `claude`/`jq`/`curl` binaries,
hub reachability, and that `CIURMA_MAX_RUNS`/`CIURMA_MAX_RUN_SECONDS` are
integers, then loops: while the board has open tasks (and fewer than
`CIURMA_MAX_RUNS` runs have happened), it invokes `claude -p` with a
kickoff prompt to register as `CIURMA_SESSION_NAME` (default
`worker-$(hostname)`), claim, execute, and complete tasks. `CIURMA_AUTONOMOUS=1`
is set for each run so the Stop hook sustains a run across multiple tasks;
the outer loop re-checks the board between runs (retrying up to 3 times
~5s apart, so a single transient blip doesn't end an overnight drain).
Each run is wall-clock-bounded by an `CIURMA_MAX_RUN_SECONDS` watchdog, and
3 consecutive failed (nonzero-exit) runs abort the worker rather than
burning the remaining run budget on a crash loop. Each run's start/end and
board count are logged to stdout with timestamps. Ctrl-C kills the child
`claude` cleanly.

Exit codes — distinct so a supervisor can tell "drained" from "gave up":
`0` board drained; `1` preflight failed or hub unreachable; `2` usage
error; `3` `CIURMA_MAX_RUNS` reached with open tasks left; `4` aborted after
3 consecutive failed runs.

`--permission-mode` is passed through to `claude` (valid values per the CLI
reference: `default`, `acceptEdits`, `plan`, `auto`, `dontAsk`,
`bypassPermissions`). The default is `acceptEdits` — file edits are
auto-approved but arbitrary shell/network actions still need allow rules, so
combine it with `--allowedTools`/`permissions.allow` configured for your
repo. Passing `bypassPermissions` (or forwarding
`--dangerously-skip-permissions`) prints a loud warning: that mode removes
every approval gate and should only run in a disposable sandbox.
