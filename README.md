# Orchestrator

Coordinate parallel Codex and agy workers and collect their results. The skills use Python 3. App-server completion waits also require Mosquitto, its publish/subscribe clients, and `lsof`.

- `skills/orchestrator/` contains the delegation playbook, its on-demand references for briefs, acceptance and documents, a compatibility command for worker-turn waits, and a file receipt watcher.
- `skills/codex-app-server/` contains a CLI and protocol reference for controlling Codex workers through the local app-server socket. With `--agy` it controls agy (Antigravity CLI) sessions in tmux, locally or over SSH. See [agy workers](skills/codex-app-server/SKILL.md#agy-workers).

## Install

From the repository root, copy both skill directories together.

```sh
mkdir -p ~/.agents/skills
cp -R skills/orchestrator skills/codex-app-server ~/.agents/skills/
```

## Wait for receipts

Give each worker a unique JSON output path. This command waits for both valid receipts, prints a JSON summary, and exits with code 1 on timeout. Add `--any` to return on the first arrival. On macOS and Linux the watcher blocks on kernel events, consuming zero model tokens while waiting.

```sh
~/.agents/skills/orchestrator/scripts/wait-receipts.py --timeout 900 reports/build.json reports/test.json
```

## Control a worker over SSH

Run [ssh_socket.py](skills/codex-app-server/scripts/ssh_socket.py) locally and pass its printed socket to the existing CLI. See [SSH setup and cleanup](skills/codex-app-server/SKILL.md#remote-workers-over-ssh).

## Control a worker

With Codex app-server running, list loaded threads and dispatch a brief per worker. Keep the exact turn IDs returned by the dispatches.

```sh
client=~/.agents/skills/codex-app-server/scripts/codex_app_server.py
bus=~/.agents/skills/codex-app-server/scripts/mqtt_bus.py
python3 -B "$client" list
python3 -B "$client" send "$thread_a" @brief-a.md --no-wait --json
python3 -B "$client" send "$thread_b" @brief-b.md --no-wait --json
python3 -B "$bus" start
python3 -B "$bus" check
python3 -B "$client" wait-any "$thread_a/$turn_a" "$thread_b/$turn_b" --timeout 3500 --json  # run as a background job
```

Remove the returned pair and repeat with the remaining pairs. When a long-lived worker thread slows down, run `python3 -B "$client" compact "$thread"` while it is idle. The orchestrator owns the bus and runs `python3 -B "$bus" stop` after all consumers finish. A waiting `send` requires the bus to be started first.
