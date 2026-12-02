# Orchestrator

Coordinate parallel Codex workers and collect their results. The two skills use Python 3 and its standard library.

- `skills/orchestrator/` contains the delegation playbook, a worker-turn listener, and a file receipt watcher.
- `skills/codex-app-server/` contains a CLI and protocol reference for controlling workers through the local Codex app-server socket.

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

## Control a worker

With the managed Codex app-server running, list its threads, choose a loaded thread ID, and send it a brief.

```sh
client=~/.agents/skills/codex-app-server/scripts/codex_app_server.py
python3 "$client" list
python3 "$client" send "$thread_id" @brief.md --json --timeout 900
```
