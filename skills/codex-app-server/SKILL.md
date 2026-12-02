---
name: codex-app-server
description: >-
  Interact with, command, steer, and collect results from local Codex CLI/TUI sessions
  over the Codex managed app-server daemon Unix socket (WebSocket + JSON-RPC 2.0).
  Use when coordinating sibling Codex sessions (for example in the same tmux session),
  dispatching prompts via turn/start, streaming progress, reading thread history,
  steering or interrupting active turns, or orchestrating multiple Codex workers in parallel.
---

# Codex App-Server Control

Control and retrieve results from local Codex sessions through the managed `codex app-server` daemon using its Unix domain socket (`~/.codex/app-server-control/app-server-control.sock`).

Zero third-party dependencies: the bundled script [codex_app_server.py](./scripts/codex_app_server.py) uses Python 3 standard library only (`socket`, `struct`, `select`, `json`, `base64`).

## Quick Workflow

### 1. Discover Active / Loaded Codex Sessions

```bash
python3 ~/.agents/skills/codex-app-server/scripts/codex_app_server.py list
```

- Returns `loaded` (currently attached/live threads in the daemon) and `recent` (recent persisted threads), each with `id`, `status`, `cwd`, `name`, and `preview`.
- **Mapping tmux panes to loaded thread IDs**:
  1. Match `cwd`, `name`, and `preview` against `tmux list-panes -a -F '#{session_name}:#{window_index}.#{pane_index} #{pane_current_command} #{pane_title} #{pane_current_path}'`.
  2. For brand-new 0-turn TUI sessions (empty `name` and `preview`), check the mtime ordering in `~/.codex/tui-thread-reference-capabilities/` — each newly opened Codex TUI creates a zero-byte file named `<thread_id>` at startup time, which aligns with the pane's process start time.

### 2. Send an Instruction and Collect the Final Reply

```bash
# Inline prompt
python3 ~/.agents/skills/codex-app-server/scripts/codex_app_server.py \
  send <thread_id> "Summarize git status and run unit tests" --json --timeout 600

# Prompt from file (recommended for long, structured specs)
python3 ~/.agents/skills/codex-app-server/scripts/codex_app_server.py \
  send <thread_id> @/path/to/brief.txt --json --timeout 1200
```

Options:
- `--json`: emit structured JSON (`threadId`, `turnId`, `status`, `error`, `reply`).
- `--stream`: stream `item/agentMessage/delta` text chunks to `stderr` while waiting.
- `--no-wait`: return immediately after `turn/start` with `turnId` (pair with `wait` later).
- `--cwd <dir>`: optionally override the turn working directory.
- `--timeout <sec>`: max seconds to wait for `turn/completed` (default `600`).

### 3. Parallel Orchestration Pattern

To run multiple Codex workers concurrently without blocking:
- Launch one `send <thread_id> @brief.txt --json` per worker in parallel background tasks (or use `--no-wait` followed by `wait <thread_id>`).
- Keep each worker scoped to disjoint directories/repos to prevent file edit conflicts.

### 4. Inspect, Wait, Steer, Interrupt, or Start a New Thread

```bash
# Inspect thread metadata, recent turns, and latest agent message
python3 ~/.agents/skills/codex-app-server/scripts/codex_app_server.py read <thread_id> --turns 3

# Attach to an already-running turn and wait for completion
python3 ~/.agents/skills/codex-app-server/scripts/codex_app_server.py wait <thread_id> --timeout 600 --json

# Mid-turn course correction (auto-resolves active turnId if --turn-id is omitted)
python3 ~/.agents/skills/codex-app-server/scripts/codex_app_server.py steer <thread_id> "Keep edits strictly inside src/"

# Abort the active turn (auto-resolves active turnId if --turn-id is omitted)
python3 ~/.agents/skills/codex-app-server/scripts/codex_app_server.py interrupt <thread_id>

# Create a brand-new headless Codex thread
python3 ~/.agents/skills/codex-app-server/scripts/codex_app_server.py start --cwd /path/to/workspace
```

## Field-Tested Pitfalls & Solutions

1. **Brand-new 0-turn TUI thread fails `thread/resume` (`-32600 no rollout found`)**:
   - A fresh Codex TUI session is already in `thread/loaded/list`, but has no rollout file on disk until its first turn begins.
   - Calling `turn/start` directly executes the turn, **but does not subscribe your WebSocket to notifications** if `thread/resume` did not succeed first.
   - `codex_app_server.py send` handles this automatically: it tries `thread/resume` (`excludeTurns: true`); on `no rollout found`, it issues `turn/start`, then retries `thread/resume` / polls `thread/read` + `thread/items/list` until the turn finishes and returns the final `agentMessage`. Once the first turn finishes, all subsequent turns subscribe cleanly via `thread/resume`.
2. **Always pass `excludeTurns: true` to `thread/resume`**:
   - Avoids pulling massive historical rollouts over the socket when subscribing to a long-lived session.
3. **WebSocket framing over Unix socket**:
   - Client-to-server frames MUST be masked per RFC 6455; server-to-client frames may be fragmented (`FIN=0`) or interleaved with Ping (`0x9`) frames that require Pong (`0xA`) replies. The bundled script implements full RFC 6455 framing.
4. **Socket path override**:
   - Default socket is `~/.codex/app-server-control/app-server-control.sock` (symlink to `/private/tmp/codex-daemon-<uid>/<hash>`). Override with `--socket /path/to/sock` or `CODEX_APP_SERVER_SOCKET`.
5. **Avoid double-quoted CLI strings containing backticks (`` ` ``) or `$`**:
   - Passing technical prompts or `steer` messages with backticks or `$` inside double quotes (`"..."`) causes `zsh`/`bash` to run command/variable substitution before Python receives the argument, corrupting the instruction or executing unintended commands.
   - Always write structured prompts/steers to a file and pass `@/path/to/brief.txt`.
6. **Stalled turns after host sleep/wake (macOS)**:
   - After macOS sleeps and wakes, an in-flight Codex worker may stay stuck in `status.type == "active"` with an orphaned upstream stream (its tmux pane stays frozen on `Working ...` and output files stop updating).
   - Verify non-invasively (`list`, artifact mtimes, or `tmux capture-pane`), then call `interrupt <thread_id>` until `status.type == "idle"` and re-dispatch the turn cleanly.
7. **Timeout budgets & re-attaching on heavy multi-stage tasks**:
   - Heavy tasks (full builds, multi-suite tests, ML calibration, device installs) routinely exceed `480s`. Pass `--timeout 600` to `900` (or `1200`) up front and pair with non-intrusive progress checks (`list`, artifact timestamps, `tmux capture-pane`) so healthy turns are not aborted prematurely.
   - If the client `send` times out while the worker is still actively progressing, do **not** send a duplicate prompt; re-attach cleanly with `wait <thread_id> --timeout <sec> --json`.

For full JSON-RPC method/notification details, see [references/protocol.md](./references/protocol.md).
