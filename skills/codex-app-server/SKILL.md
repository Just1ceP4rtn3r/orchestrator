---
name: codex-app-server
description: Dispatch work to Codex sessions over the local app-server socket and wait for exact turn results through MQTT.
---

# Codex app-server and MQTT

## Orchestrate with short receipts

1. Dispatch each assignment once with `send --no-wait`. Keep each returned thread and turn ID. Ask workers for receipts of at most eight lines with the outcome, artifact paths, checks, and limits.
2. The orchestrator starts and checks the shared bus after dispatch. Workers who need to wait check and reuse that bus. The owner handles startup and shutdown.
3. Run one blocking `wait-any` for the remaining pairs. Process the returned pair, remove it, and repeat with the remaining set. Avoid model-driven polling, status loops, and full thread-history reads.
4. After consumers exit, the owner stops the bus and verifies the processes and listener are gone. Only the owner installs a cleanup trap. If stop refuses because a waiter is active, let the waiter finish or exit it through its owner before retrying.

```bash
CLI=~/.agents/skills/codex-app-server/scripts/codex_app_server.py
BUS=~/.agents/skills/codex-app-server/scripts/mqtt_bus.py

python3 -B "$CLI" send THREAD @/absolute/path/brief.txt --no-wait --json
python3 -B "$BUS" start
python3 -B "$BUS" check
python3 -B "$CLI" wait-any THREAD_A/TURN_A THREAD_B/TURN_B --timeout 600 --json
python3 -B "$BUS" stop
```

`wait-any` caps reply text at 1,500 characters by default. Use `--full` when the complete reply is required. Prefer artifact paths and compact JSON errors with IDs over transcripts. A wait timeout leaves the turn running. Reattach to the same pair.

For a waiting `send`, start and check the bus before dispatch. The client checks bus health before starting that turn. Every send writes an ID/status journal before `turn/start` and records the returned turn ID before watch registration. The journal contains zero prompt copies. If dispatch is uncertain, use the journal path and available IDs to reconcile the outcome. Never resubmit an uncertain dispatch.

## Runtime and ownership

The app-server uses a Unix socket. Set `CODEX_APP_SERVER_SOCKET` or use the client's global `--socket` option. Export the socket environment variable for bus health checks, including when using the client flag. Python 3, Mosquitto, its publish/subscribe clients, and `lsof` are required. The broker binds to all interfaces with anonymous access. Run it on a trusted network. The default runtime is `/tmp/agent-work/codex-app-server/mqtt-service`. Dispatch journals live under its `logs/dispatch` directory by default. Set `CODEX_DISPATCH_JOURNAL_DIR` to override the journal directory. Use a distinct `CODEX_BUS_DIR` and `CODEX_MQTT_PORT` for an isolated run and pass the same environment to all participants.

MQTT carries completion hints. The client reads the exact terminal result and final assistant reply from app-server. A cached terminal event supports late waiters and replay. See [protocol details](references/protocol.md).

## Inspect and control a worker

Use `list` to discover loaded and recent threads. When matching a loaded thread to a tmux pane, compare its working directory, name, and preview. For fresh zero-turn sessions, compare thread capability file timestamps in `~/.codex/tui-thread-reference-capabilities/` with pane start times.

```bash
python3 -B "$CLI" read THREAD --turns 3
python3 -B "$CLI" wait THREAD --turn-id TURN --timeout 600 --json
python3 -B "$CLI" steer THREAD @/absolute/path/adjustment.txt --turn-id TURN
python3 -B "$CLI" interrupt THREAD --turn-id TURN
python3 -B "$CLI" start --cwd /path/to/workspace
```

Use a file for a technical brief or steering message to avoid shell expansion. After macOS sleep or a long delay, compare artifact timestamps or inspect the pane before treating a turn as stalled. Reattach to its exact IDs after a timeout.
