# Codex App-Server Unix Socket Protocol Reference

## Transport & Handshake

1. **Socket location**:
   - Managed daemon symlink: `~/.codex/app-server-control/app-server-control.sock`
   - Resolves to `/private/tmp/codex-daemon-<uid>/<digest>` (or inspect via `lsof -U -a -p <daemon_pid>`).
2. **WebSocket Upgrade (RFC 6455 over `AF_UNIX`)**:
   - Send standard HTTP/1.1 upgrade request (`Host: localhost`, `Upgrade: websocket`, `Connection: Upgrade`, random 16-byte Base64 `Sec-WebSocket-Key`, `Sec-WebSocket-Version: 13`).
   - Verify `HTTP/1.1 101 Switching Protocols`.
   - All client→server text frames (`opcode = 0x1`) MUST be masked; handle server→client fragmented frames (`FIN = 0`, `opcode = 0x0`) and respond to Ping (`0x9`) with Pong (`0xA`).
3. **JSON-RPC 2.0 Initialization**:
   - Request:
     ```json
     {
       "jsonrpc": "2.0",
       "id": 1,
       "method": "initialize",
       "params": {
         "clientInfo": {"name": "agy-app-server-cli", "version": "1.0.0"},
         "capabilities": {"experimentalApi": true}
       }
     }
     ```
   - Follow immediately with notification `{"jsonrpc": "2.0", "method": "initialized", "params": {}}`.

## Core Client Requests

| Method | Required / Key Params | Purpose |
| --- | --- | --- |
| `thread/loaded/list` | `{}` | List currently loaded (live) thread IDs in the daemon |
| `thread/list` | `{"limit": 15}` | List recent persisted threads with status/cwd/name/preview |
| `thread/read` | `{"threadId": "<id>"}` | Read thread metadata and live `status` (`idle`, `active`, etc.) |
| `thread/turns/list` | `{"threadId": "<id>", "limit": 5}` | List recent turns and their statuses/IDs |
| `thread/items/list` | `{"threadId": "<id>", "turnId": "<tid>"}` | Fetch completed items (including `agentMessage`) for a turn |
| `thread/start` | `{"cwd": "...", "model": "..."}` | Create a new Codex thread |
| `thread/resume` | `{"threadId": "<id>", "excludeTurns": true}` | Subscribe current connection to a thread's notifications |
| `turn/start` | `{"threadId": "<id>", "input": [{"type": "text", "text": "..."}]}` | Submit a user prompt and begin execution |
| `turn/steer` | `{"threadId": "<id>", "expectedTurnId": "<tid>", "input": [...]}` | Inject mid-turn guidance into an in-progress turn |
| `turn/interrupt` | `{"threadId": "<id>", "turnId": "<tid>"}` | Abort an in-progress turn |

## Core Server Notifications

- `turn/started`: announces turn start (`params.turn.id`).
- `item/agentMessage/delta`: streaming assistant reply text (`params.delta`).
- `item/completed`: completed item payload (`params.item.type == "agentMessage"`).
- `turn/completed`: terminal turn event (`params.turn.status` is `"completed"`, `"interrupted"`, or `"failed"`).
- `thread/status/changed`: thread lifecycle transitions (`active`, `idle`, `systemError`).

## Edge Cases Observed in Production

- **Fresh 0-turn TUI thread**: Appears in `thread/loaded/list`, but `thread/resume` returns `-32600 no rollout found for thread id ...` because no rollout file exists on disk yet. Calling `turn/start` directly launches the turn and creates the rollout, after which `thread/resume` succeeds (or `thread/read` + `thread/items/list` can retrieve the result once `status.type == "idle"`).
- **Schema inspection**: If the daemon upgrades in the future, run `<codex-binary> app-server generate-json-schema --out /tmp/schema` to inspect exact request/notification definitions.
