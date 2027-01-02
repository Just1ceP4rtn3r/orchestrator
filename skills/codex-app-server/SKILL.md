---
name: codex-app-server
description: Control Codex and agy (Antigravity CLI) worker sessions, local or over SSH. Dispatch work, steer, interrupt, compact, and wait in the background for exact turn results. Codex uses the app-server socket and MQTT, agy uses tmux.
---

# Codex app-server and MQTT

For agy workers, read [agy workers](#agy-workers) and the discovery rules below. The other sections cover Codex.

## Remote workers over SSH

Keep one tunnel per remote socket running in a separate terminal or background job.
Use the remote worker's actual absolute socket path. The SSH account needs access
to that socket and OpenSSH must allow Unix socket forwarding. Set up trusted host
keys and noninteractive authentication first.

```sh
skills=~/.agents/skills; [ -d "$skills/codex-app-server" ] || skills=~/.claude/skills
scripts="$skills/codex-app-server/scripts"
python3 -B "$scripts/ssh_socket.py" -p 2222 user@host /home/user/.codex2/app-server-control/app-server-control.sock
```

The printed path is a private local listener. Verify remote access with `list`
before selecting workers. In another shell, substitute the printed path below.

```sh
skills=~/.agents/skills; [ -d "$skills/codex-app-server" ] || skills=~/.claude/skills
scripts="$skills/codex-app-server/scripts"
sock=/path/printed/by/helper
python3 -B "$scripts/codex_app_server.py" --socket "$sock" list
```

Keep the same `--socket "$sock"` before every command including `send`, `steer`
and `wait-any`. Group worker IDs by host and socket. Brief files and MQTT run
locally, while worker cwd and task files are remote. No remote skill is required.
Keep the tunnel until all waits finish. Stop the helper with Ctrl-C or SIGTERM
and verify the listener is gone. After a disconnect, reconnect and check the
thread before retrying a dispatch.

## Mandatory first step: discover and select workers

Whenever `codex-app-server` is enabled, the **first step before any dispatch** is to discover existing available workers and let the user choose which ones to use:

1. Prioritize user-specified locations first (for example, panes in the same tmux session/window via `tmux list-panes`).
2. Inspect each candidate `codex` process's `CODEX_HOME` environment variable (never assume every pane uses `~/.codex`; workers may run under custom `CODEX_HOME` directories) and run `list` with `--socket "$CODEX_HOME/app-server-control/app-server-control.sock"` against every relevant socket.
3. Map each candidate with its tmux pane (if any), `CODEX_HOME` / socket, thread ID, status (`idle`/`active`), working directory (`cwd`), and title/preview.
4. Present the discovered candidates to the user as selectable options (e.g., via `ask_question` / `AskUserQuestion` with multi-select when multiple workers are needed, or a concise numbered list if no interactive prompt tool is available) so the user decides which workers to assign.
5. **Strict prohibition**: NEVER spawn or start a new worker thread (`codex_app_server.py start`, a new tmux pane, or a headless thread) on your own—not even as a fallback if a selected thread errors or looks uninitialized. If no suitable worker is available or a selected worker fails, report the issue and ask the user to pick another existing worker or explicitly approve creating one.

## agy workers

The same CLI controls interactive agy (Antigravity CLI) sessions running in tmux.
Put `--agy` first. Commands and result fields match Codex: `list`, `read`, `send`,
`steer`, `interrupt`, `compact`, `wait`, `wait-any`, `start`. MQTT, a bus and a
socket tunnel are not used. Worker hosts need Linux, tmux and Python 3.

```sh
skills=~/.agents/skills; [ -d "$skills/codex-app-server" ] || skills=~/.claude/skills
CLI="$skills/codex-app-server/scripts/codex_app_server.py"
# Drop the --ssh options for workers on this machine.
python3 -B "$CLI" --agy --ssh user@host --ssh-port 2222 list
python3 -B "$CLI" --agy --ssh user@host --ssh-port 2222 send THREAD @/absolute/path/brief.txt --no-wait
python3 -B "$CLI" --agy --ssh user@host --ssh-port 2222 wait-any THREAD_A/TURN_A THREAD_B/TURN_B --timeout 3500 --json  # background job
```

- **Discovery**: `list` covers every agy process in tmux under your user, across separate `HOME` directories and tmux servers. The user still selects the workers, and you never `start` one unasked. A session without a conversation yet is listed and addressed by its pane, such as `%5`; `send` returns its thread ID.
- **IDs**: a thread is the conversation UUID and a turn is a step number. Pass both exactly as `send` returned them.
- **SSH**: briefs are read locally and nothing is installed remotely. `wait` and `wait-any` reattach after a lost connection. A lost `send` reports `uncertain`: check with `read` and never resend blindly. Run one `wait-any` per host.
- **Waiting**: run it as a host background job, exactly as for Codex; the host wakes you when it exits. Status is `completed`, `failed`, `interrupted`, `needs_input` or `exited`. Only `completed` exits 0. The others exit 2, and errors such as `wait_timeout` exit 1.
- **Background tasks**: a turn finishes only after the worker's background tasks end, because agy resumes the turn when they do. If the worker deliberately leaves one running, such as a dev server, add `--ignore-background`. In the `background` state the worker still takes input at once, and its tasks keep running: use `steer` to change the work in progress, so your existing wait stays valid, or `send` to start a new turn, which returns `backgroundTasks: true`. `interrupt` cannot stop background tasks; `steer` the worker to stop them. `compact` needs an idle worker.
- **`needs_input`**: the worker shows a question or approval, and the result includes its screen. Pick with `answer THREAD --option N`, then wait on the same turn again. Take approvals and user decisions to the user.
- **`steer`** delivers at the worker's next step and stays in the same turn. It works while the turn is `running` or `background`. `delivered: false` means the worker has not read it yet; check with `read` and do not repeat it.
- **`send` refuses** with `"dispatched": false` when a turn is running, its input box holds a draft, or the pane is in copy mode. Never clear someone's draft; ask the user. `screen THREAD` shows the pane.
- **`compact`** returns a turn ID. Wait on it before the next `send`.
- Dispatch journals are on the worker host in `/tmp/agent-work/codex-app-server/agy`; set `AGY_WORKER_DIR` there to move them.

agy publishes no API for controlling a running session from outside, so this backend types into the pane and reads agy's own state files. Checked with agy 1.6.6 and 1.6.7. After an agy upgrade, run `list` and one trivial turn before real work.

## Orchestrate with short receipts

1. After the user selects the target worker(s) in the discovery step above, dispatch each assignment once with `send --no-wait` (passing `--socket` for any worker not on the default socket). Keep each returned thread and turn ID. Ask workers for receipts of at most eight lines with the outcome, artifact paths, checks, and limits.
2. The orchestrator starts and checks the shared bus after dispatch. Workers who need to wait check and reuse that bus. The owner handles startup and shutdown.
3. Run one `wait-any` for the remaining pairs on each socket (a single `wait-any` invocation binds to one `--socket` / `CODEX_APP_SERVER_SOCKET`) as a host background job (Claude Code: Bash `run_in_background`; Codex: a background exec session), with `--timeout` at least 1.5× the expected worker turn (default 3500). The host wakes you when it exits. Never run it in the foreground with a short timeout: each timeout wake costs a full orchestrator turn. Process the returned pair, remove it, and repeat with the remaining set. Avoid model-driven polling, `sleep` loops, status loops, and full thread-history reads.
4. Start the bus once per task and keep it until the last consumer exits; do not stop and restart it between rounds. After consumers exit, the owner stops the bus and verifies the processes and listener are gone. Only the owner installs a cleanup trap. If stop refuses because a waiter is active, let the waiter finish or exit it through its owner before retrying.
5. Thread arguments must be bare thread UUIDs (`THREAD/TURN` pairs are two UUIDs). Briefs passed as `@path` must be absolute, readable, and non-empty. The client rejects violations with `invalid_brief_path`, `brief_unreadable`, `empty_brief`, or an argument error before writing any journal or contacting the worker (`"dispatched": false`); fix the argument and send again.

```bash
skills=~/.agents/skills; [ -d "$skills/codex-app-server" ] || skills=~/.claude/skills
CLI="$skills/codex-app-server/scripts/codex_app_server.py"
BUS="$skills/codex-app-server/scripts/mqtt_bus.py"

python3 -B "$CLI" send THREAD @/absolute/path/brief.txt --no-wait --json
python3 -B "$BUS" start
python3 -B "$BUS" check
python3 -B "$CLI" wait-any THREAD_A/TURN_A THREAD_B/TURN_B --timeout 3500 --json  # background job
python3 -B "$BUS" stop
```

`wait-any` caps reply text at 1,500 characters by default. Use `--full` when the complete reply is required. Prefer artifact paths and compact JSON errors with IDs over transcripts. A wait timeout leaves the turn running. Reattach to the same pair.

For a waiting `send`, start and check the bus before dispatch. The client checks bus health before starting that turn. Every send writes an ID/status journal before `turn/start` and records the returned turn ID before watch registration. The journal contains zero prompt copies. If dispatch is uncertain, use the journal path and available IDs to reconcile the outcome. Never resubmit an uncertain dispatch.

## Runtime and ownership

The app-server uses a Unix socket. Set `CODEX_APP_SERVER_SOCKET` or use the client's global `--socket` option. Export the socket environment variable for bus health checks, including when using the client flag. Python 3, Mosquitto, its publish/subscribe clients, and `lsof` are required. The broker binds to all interfaces with anonymous access. Run it on a trusted network. The default runtime is `/tmp/agent-work/codex-app-server/mqtt-service`. Dispatch journals live under its `logs/dispatch` directory by default. Set `CODEX_DISPATCH_JOURNAL_DIR` to override the journal directory. Use a distinct `CODEX_BUS_DIR` and `CODEX_MQTT_PORT` for an isolated run and pass the same environment to all participants.

MQTT carries completion hints. The client reads the exact terminal result and final assistant reply from app-server. A cached terminal event supports late waiters and replay. See [protocol details](references/protocol.md).

## Inspect and control a worker

Use `list` to discover loaded and recent threads. When matching a loaded thread to a tmux pane, compare its working directory, name, and preview. For fresh zero-turn sessions, compare thread capability file timestamps in `$CODEX_HOME/tui-thread-reference-capabilities/` with pane start times.

```bash
python3 -B "$CLI" read THREAD --turns 3
python3 -B "$CLI" wait THREAD --turn-id TURN --timeout 600 --json
python3 -B "$CLI" steer THREAD @/absolute/path/adjustment.txt --turn-id TURN
python3 -B "$CLI" interrupt THREAD --turn-id TURN
python3 -B "$CLI" compact THREAD   # idle threads only; starts thread/compact/start
python3 -B "$CLI" start --cwd /path/to/workspace  # ONLY when the user explicitly asks to create a new worker; never call autonomously
```

Use `compact` when a long-lived worker thread has grown slow (see the orchestrator skill's turn-sizing rule). Run it only while the thread is idle, then confirm with `list` that the thread is idle again before the next `send`. Compaction runs asynchronously; the command returns once it has started.

Use a file for a technical brief or steering message to avoid shell expansion. After macOS sleep or a long delay, compare artifact timestamps or inspect the pane before treating a turn as stalled. Reattach to its exact IDs after a timeout.
