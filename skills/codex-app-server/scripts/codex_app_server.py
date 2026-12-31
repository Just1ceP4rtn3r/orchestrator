#!/usr/bin/env python3
"""Zero-dependency CLI client for local Codex app-server over Unix socket WebSocket."""
import argparse
import base64
import json
import math
import os
import re
import socket
import struct
import sys
import time
import tempfile
import uuid
from pathlib import Path
import mqtt_bus

DEFAULT_SOCKET = os.environ.get(
    "CODEX_APP_SERVER_SOCKET",
    os.path.expanduser("~/.codex/app-server-control/app-server-control.sock"),
)


TERMINAL = {"completed", "failed", "interrupted"}
JOURNAL_DIR = mqtt_bus.ROOT / 'logs/dispatch'


class CommandError(RuntimeError):
    def __init__(self, code, **details):
        super().__init__(code)
        self.details = {"error": code, **details}


class RpcError(RuntimeError):
    pass


class AppServerClient:
    """Minimal RFC 6455 WebSocket + JSON-RPC 2.0 client over AF_UNIX."""

    def __init__(self, sock_path=DEFAULT_SOCKET, client_name="agy-app-server-cli", client_version="1.0.0", timeout=30.0):
        self.sock_path = os.path.expanduser(sock_path)
        self.client_name = client_name
        self.client_version = client_version
        self.timeout = timeout
        self.sock = None
        self.buf = bytearray()
        self.next_id = 1
        self.notifications = []

    def connect(self):
        try:
            return self._connect()
        except Exception:
            self.close()
            raise

    def _connect(self):
        if not os.path.exists(self.sock_path):
            raise FileNotFoundError(
                f"Codex app-server socket not found at {self.sock_path}. "
                "Verify the Codex daemon is running or pass --socket."
            )
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        deadline = time.monotonic() + self.timeout
        self._set_deadline(deadline)
        self.sock.connect(self.sock_path)

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            "GET / HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._set_deadline(deadline)
        self.sock.sendall(req)

        while b"\r\n\r\n" not in self.buf:
            self._set_deadline(deadline)
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("EOF during WebSocket handshake")
            self.buf.extend(chunk)
        sep = self.buf.index(b"\r\n\r\n")
        header = bytes(self.buf[:sep]).decode("utf-8", errors="replace")
        del self.buf[:sep + 4]
        status_line = header.splitlines()[0] if header else ""
        if "101" not in status_line:
            raise RuntimeError(f"WebSocket upgrade rejected: {status_line}")

        init_res = self.request(
            "initialize",
            {
                "clientInfo": {"name": self.client_name, "version": self.client_version},
                "capabilities": {"experimentalApi": True},
            },
        )
        self.notify("initialized", {})
        return init_res

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            finally:
                self.sock = None
                self.buf.clear()

    def _set_deadline(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("WebSocket deadline exceeded")
        self.sock.settimeout(remaining)

    def _read_exact(self, n, deadline):
        while len(self.buf) < n:
            self._set_deadline(deadline)
            chunk = self.sock.recv(min(65536, max(4096, n - len(self.buf))))
            if not chunk:
                raise EOFError("WebSocket closed by daemon")
            self.buf.extend(chunk)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def _ws_send_frame(self, opcode, payload: bytes):
        mask = os.urandom(4)
        hdr = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length < 126:
            hdr.append(0x80 | length)
        elif length < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", length))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", length))
        hdr.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(hdr) + masked)

    def _ws_recv_text(self, deadline):
        fragments = bytearray()
        while True:
            self._set_deadline(deadline)
            b1, b2 = self._read_exact(2, deadline=deadline)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2, deadline=deadline))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8, deadline=deadline))[0]
            mask_key = self._read_exact(4, deadline=deadline) if masked else None
            payload = self._read_exact(length, deadline=deadline) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x9:  # Ping
                self._set_deadline(deadline)
                self._ws_send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x8:  # Close
                raise EOFError("WebSocket close frame received")

            if opcode != 0x0:
                fragments = bytearray(payload)
            else:
                fragments.extend(payload)

            if fin:
                return fragments.decode("utf-8", errors="replace")

    def send_json(self, obj):
        self._ws_send_frame(0x1, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def notify(self, method, params):
        self.send_json({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method, params, timeout=None):
        req_id = self.next_id
        self.next_id += 1
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        try:
            self._set_deadline(deadline)
            self.send_json({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            while True:
                self._set_deadline(deadline)
                msg = json.loads(self._ws_recv_text(deadline))
                if msg.get("id") == req_id:
                    if "error" in msg:
                        raise RpcError(f"RPC {method} error: {msg['error']}")
                    return msg["result"]
                if len(self.notifications) < 100:
                    self.notifications.append(msg)
        except RpcError:
            raise
        except Exception:
            self.close()
            raise


THREAD_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def thread_id_arg(value):
    if not THREAD_ID_RE.match(value):
        raise argparse.ArgumentTypeError(f"expected a bare thread UUID, got {value!r}")
    return value


def load_text(arg: str) -> str:
    if arg.startswith("@"):
        path = arg[1:]
        name = os.path.basename(path)
        if not os.path.isabs(path) or not name or name.startswith("."):
            raise CommandError("invalid_brief_path", path=path, dispatched=False)
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError as exc:
            raise CommandError("brief_unreadable", path=path, cause=type(exc).__name__,
                               dispatched=False) from None
        if not text.strip():
            raise CommandError("empty_brief", path=path, dispatched=False)
        return text
    if not arg.strip():
        raise CommandError("empty_prompt", dispatched=False)
    return arg


def _extract_item_text(item) -> str:
    if not isinstance(item, dict):
        return ""
    if isinstance(item.get("text"), str):
        return item["text"]
    content = item.get("content")
    if isinstance(content, list):
        parts = [c["text"] for c in content if isinstance(c, dict) and isinstance(c.get("text"), str)]
        return "".join(parts)
    return ""


def _page_items(client, method, params):
    cursors = set()
    params = {"limit": 100, **params}
    while True:
        page = client.request(method, params)
        yield from page["data"]
        cursor = page.get("nextCursor")
        if not cursor:
            return
        if cursor in cursors:
            raise RuntimeError("Repeated app-server pagination cursor")
        cursors.add(cursor)
        params = {**params, "cursor": cursor}


def find_turn(client, thread, turn):
    """Read the exact turn across newest-first pages, or raise if absent."""
    for candidate in _page_items(client, "thread/turns/list", {"threadId": thread}):
        if turn is None or candidate["id"] == turn:
            return candidate
    raise CommandError("turn_not_found", threadId=thread, turnId=turn)


def _resolve_active_turn_id(client, thread_id):
    turns = _page_items(client, "thread/turns/list", {"threadId": thread_id})
    latest = next(turns, None)
    if latest is None:
        return None
    if latest.get("status") == "inProgress":
        return latest["id"]
    return next((t["id"] for t in turns if t.get("status") == "inProgress"), latest["id"])


def _read_latest_reply(client, thread_id, turn_id=None):
    target = find_turn(client, thread_id, turn_id)
    tid = target["id"]
    final = legacy = None
    for entry in _page_items(client, "thread/items/list", {"threadId": thread_id, "turnId": tid}):
        if "item" in entry and entry.get("turnId") != tid:
            continue
        item = entry.get("item", entry)
        if item.get("type") != "agentMessage":
            continue
        phase = item.get("phase")
        if phase == "final_answer":
            final = item
        elif phase is None:
            legacy = item
    message = final if final is not None else legacy
    return {
        "threadId": thread_id,
        "turnId": tid,
        "status": target["status"],
        "error": target.get("error"),
        "reply": _extract_item_text(message),
        "phase": message.get("phase") if message is not None else None,
    }


def _terminal_reply(client, thread_id, turn_id):
    result = _read_latest_reply(client, thread_id, turn_id)
    if result["status"] not in TERMINAL:
        raise CommandError("turn_not_terminal", threadId=thread_id, turnId=turn_id,
                           status=result["status"])
    return result


def _wait_for_turn_completion(client, thread_id, turn_id=None, timeout=600, stream_deltas=False):
    if turn_id is None:
        turn_id = _resolve_active_turn_id(client, thread_id)
    if not turn_id:
        raise CommandError("turn_not_found", threadId=thread_id, turnId=turn_id)
    try:
        find_turn(client, thread_id, turn_id)
        mqtt_bus.wait(client.sock_path, thread_id, turn_id, timeout)
        return _terminal_reply(client, thread_id, turn_id)
    except CommandError:
        raise
    except TimeoutError:
        raise CommandError("wait_timeout", threadId=thread_id, turnId=turn_id,
                           interrupted=False) from None
    except Exception as exc:
        raise CommandError("wait_failed", threadId=thread_id, turnId=turn_id,
                           cause=type(exc).__name__) from None


def _subscribe_thread(client: AppServerClient, thread_id: str) -> bool:
    try:
        client.request("thread/resume", {"threadId": thread_id, "excludeTurns": True})
        return True
    except RuntimeError as exc:
        if "no rollout found" in str(exc):
            return False
        raise


def cmd_list(client: AppServerClient, args):
    loaded = client.request("thread/loaded/list", {}).get("data", [])
    recent = client.request("thread/list", {"limit": args.limit}).get("data", [])
    loaded_set = set(loaded)
    out = {"loaded": [], "recent": []}
    for tid in loaded:
        try:
            t = client.request("thread/read", {"threadId": tid}).get("thread", {})
        except Exception as exc:
            t = {"id": tid, "error": str(exc)}
        out["loaded"].append({
            "id": tid,
            "status": t.get("status"),
            "cwd": t.get("cwd"),
            "name": t.get("name"),
            "preview": (t.get("preview") or "")[:80],
        })
    for t in recent:
        out["recent"].append({
            "id": t.get("id"),
            "loaded": t.get("id") in loaded_set,
            "status": t.get("status"),
            "cwd": t.get("cwd"),
            "name": t.get("name"),
            "preview": (t.get("preview") or "")[:80],
        })
    print(json.dumps(out, ensure_ascii=False, indent=2))


def cmd_read(client: AppServerClient, args):
    meta = client.request("thread/read", {"threadId": args.thread_id})
    turns = client.request("thread/turns/list", {"threadId": args.thread_id, "limit": args.turns})
    latest = None
    turn_list = turns.get("data", [])
    if turn_list:
        latest = _read_latest_reply(client, args.thread_id, turn_id=turn_list[0]["id"])
    print(json.dumps({"thread": meta.get("thread"), "turns": turn_list, "latest": latest}, ensure_ascii=False, indent=2))


def cmd_start(client: AppServerClient, args):
    params = {}
    if args.cwd:
        params["cwd"] = os.path.abspath(args.cwd)
    if args.model:
        params["model"] = args.model
    res = client.request("thread/start", params)
    print(json.dumps(res, ensure_ascii=False, indent=2))


def _write_journal(path, record):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        candidate = Path(out.name)
        try:
            json.dump(record, out, separators=(",", ":"))
            out.flush()
            os.fsync(out.fileno())
            os.replace(candidate, path)
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            candidate.unlink(missing_ok=True)


def _print_result(result, args):
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")) if args.json else result["reply"])
    if result["status"] != "completed":
        raise SystemExit(2)


def cmd_send(client, args):
    text = load_text(args.prompt)
    if not args.no_wait:
        try:
            mqtt_bus.check()
        except Exception as exc:
            raise CommandError("bus_unhealthy", threadId=args.thread_id,
                               cause=type(exc).__name__, dispatched=False) from None

    params = {"threadId": args.thread_id, "input": [{"type": "text", "text": text}]}
    if args.cwd:
        params["cwd"] = os.path.abspath(args.cwd)

    journal_dir = Path(os.environ.get("CODEX_DISPATCH_JOURNAL_DIR", JOURNAL_DIR))
    journal_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    dispatch_id = uuid.uuid4().hex
    path = journal_dir / (dispatch_id + ".json")
    record = {"dispatchId": dispatch_id, "threadId": args.thread_id,
              "turnId": None, "status": "dispatching"}
    _write_journal(path, record)
    details = {"threadId": args.thread_id, "journal": str(path)}
    turn_id = None
    try:
        response = client.request("turn/start", params)
        turn_id = response["turn"]["id"]
        if not isinstance(turn_id, str) or not turn_id:
            turn_id = None
            raise ValueError("Invalid turn ID")
        _write_journal(path, dict(record, turnId=turn_id, status="started"))
    except RpcError:
        try:
            _write_journal(path, dict(record, status="rejected"))
        except OSError:
            raise CommandError("dispatch_journal_failed", **details) from None
        raise CommandError("dispatch_rejected", **details) from None
    except (Exception, KeyboardInterrupt) as exc:
        raise CommandError("dispatch_uncertain", **details, turnId=turn_id,
                           cause=type(exc).__name__) from None
    try:
        mqtt_bus.register(client.sock_path, args.thread_id, turn_id)
    except Exception as exc:
        raise CommandError("watch_registration_failed", **details, turnId=turn_id,
                           cause=type(exc).__name__) from None
    if args.no_wait:
        print(json.dumps({**details, "turnId": turn_id, "started": True}, separators=(",", ":")))
        return
    try:
        result = _wait_for_turn_completion(client, args.thread_id, turn_id, args.timeout)
    except CommandError as exc:
        exc.details["journal"] = str(path)
        raise
    _print_result(result, args)


def cmd_wait(client, args):
    _print_result(_wait_for_turn_completion(client, args.thread_id, args.turn_id, args.timeout), args)


def positive_timeout(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("timeout must be finite and positive")
    return seconds


def parse_pair(value):
    thread, sep, turn = value.partition("/")
    if not sep or not THREAD_ID_RE.match(thread) or not THREAD_ID_RE.match(turn):
        raise argparse.ArgumentTypeError(f"expected THREAD/TURN UUIDs, got {value!r}")
    return thread, turn


def cmd_wait_any(client, args):
    pairs = args.pairs
    try:
        thread, turn = mqtt_bus.wait_any(client.sock_path, pairs, args.timeout)
    except TimeoutError:
        raise CommandError("wait_timeout", pairs=pairs, interrupted=False) from None
    except Exception as exc:
        raise CommandError("wait_failed", pairs=pairs, cause=type(exc).__name__) from None
    if (thread, turn) not in pairs:
        raise CommandError("unexpected_wake", threadId=thread, turnId=turn)
    try:
        result = _terminal_reply(client, thread, turn)
    except CommandError:
        raise
    except Exception as exc:
        raise CommandError("result_read_failed", threadId=thread, turnId=turn,
                           cause=type(exc).__name__) from None
    if not args.full and len(result["reply"]) > 1500:
        result["reply"] = result["reply"][:1500]
        result["truncated"] = True
    _print_result(result, args)


def cmd_steer(client: AppServerClient, args):
    _subscribe_thread(client, args.thread_id)
    turn_id = args.turn_id or _resolve_active_turn_id(client, args.thread_id)
    if not turn_id:
        raise RuntimeError(f"No turnId found for thread {args.thread_id}")
    res = client.request(
        "turn/steer",
        {
            "threadId": args.thread_id,
            "expectedTurnId": turn_id,
            "input": [{"type": "text", "text": load_text(args.prompt)}],
        },
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_interrupt(client: AppServerClient, args):
    _subscribe_thread(client, args.thread_id)
    turn_id = args.turn_id or _resolve_active_turn_id(client, args.thread_id)
    if not turn_id:
        raise RuntimeError(f"No turnId found for thread {args.thread_id}")
    res = client.request("turn/interrupt", {"threadId": args.thread_id, "turnId": turn_id})
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_compact(client: AppServerClient, args):
    if not _subscribe_thread(client, args.thread_id):
        raise CommandError("thread_not_found", threadId=args.thread_id)
    client.request("thread/compact/start", {"threadId": args.thread_id})
    print(json.dumps({"threadId": args.thread_id, "compactStarted": True}, separators=(",", ":")))


def main():
    if sys.argv[1:2] == ["--agy"]:
        import agy_backend
        try:
            return agy_backend.main(sys.argv[2:], load_text)
        except CommandError as exc:
            print(json.dumps(exc.details, separators=(",", ":")), file=sys.stderr)
            raise SystemExit(1) from None
    parser = argparse.ArgumentParser(description="Control local Codex sessions via app-server Unix socket",
                                     epilog="Put --agy first to control agy workers instead: --agy --help")
    parser.add_argument("--socket", default=DEFAULT_SOCKET, help="Path to Codex app-server Unix socket")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List loaded and recent threads")
    p_list.add_argument("--limit", type=int, default=15)

    p_read = sub.add_parser("read", help="Read thread metadata, recent turns, and latest reply")
    p_read.add_argument("thread_id", type=thread_id_arg)
    p_read.add_argument("--turns", type=int, default=3)

    p_start = sub.add_parser("start", help="Start a brand-new Codex thread")
    p_start.add_argument("--cwd", help="Working directory for the new thread")
    p_start.add_argument("--model", help="Optional model override")

    p_send = sub.add_parser("send", help="Subscribe to a thread, start a turn, and collect the reply")
    p_send.add_argument("thread_id", type=thread_id_arg)
    p_send.add_argument("prompt", help="Prompt text or @/path/to/file")
    p_send.add_argument("--cwd", help="Optional cwd override for this turn")
    p_send.add_argument("--timeout", type=positive_timeout, default=600.0)
    p_send.add_argument("--no-wait", action="store_true")
    p_send.add_argument("--stream", action="store_true", help="Deprecated: MQTT mode returns final replies only")
    p_send.add_argument("--json", action="store_true", help="Output structured JSON")

    p_wait = sub.add_parser("wait", help="Wait for an active turn on a thread to complete")
    p_wait.add_argument("thread_id", type=thread_id_arg)
    p_wait.add_argument("--turn-id", help="Optional expected turnId")
    p_wait.add_argument("--timeout", type=positive_timeout, default=600.0)
    p_wait.add_argument("--stream", action="store_true")
    p_wait.add_argument("--json", action="store_true")

    p_any = sub.add_parser("wait-any", help="Wait for any exact THREAD/TURN pair")
    p_any.add_argument("pairs", nargs="+", type=parse_pair)
    p_any.add_argument("--timeout", type=positive_timeout, default=600.0)
    p_any.add_argument("--json", action="store_true")
    p_any.add_argument("--full", action="store_true", help="Return the entire final reply")

    p_steer = sub.add_parser("steer", help="Send mid-turn guidance to an active turn")
    p_steer.add_argument("thread_id", type=thread_id_arg)
    p_steer.add_argument("prompt", help="Steering text or @/path/to/file")
    p_steer.add_argument("--turn-id", help="Optional expectedTurnId (auto-resolved if omitted)")

    p_int = sub.add_parser("interrupt", help="Interrupt an active turn")
    p_int.add_argument("thread_id", type=thread_id_arg)
    p_int.add_argument("--turn-id", help="Optional turnId (auto-resolved if omitted)")

    p_compact = sub.add_parser("compact", help="Compact an idle thread's context (thread/compact/start)")
    p_compact.add_argument("thread_id", type=thread_id_arg)

    args = parser.parse_args()
    client = AppServerClient(sock_path=args.socket)
    try:
        client.connect()
        handlers = {
            "list": cmd_list,
            "read": cmd_read,
            "start": cmd_start,
            "send": cmd_send,
            "wait": cmd_wait,
            "wait-any": cmd_wait_any,
            "steer": cmd_steer,
            "interrupt": cmd_interrupt,
            "compact": cmd_compact,
        }
        handlers[args.cmd](client, args)
    except CommandError as exc:
        print(json.dumps(exc.details, separators=(",", ":")), file=sys.stderr)
        raise SystemExit(1) from None
    except (Exception, KeyboardInterrupt) as exc:
        details = {"error": type(exc).__name__, "command": args.cmd}
        for attr, key in (("thread_id", "threadId"), ("turn_id", "turnId"), ("pairs", "pairs")):
            value = getattr(args, attr, None)
            if value is not None:
                details[key] = value
        if args.cmd == "start":
            details["outcome"] = "uncertain" if client.next_id > 2 else "not_dispatched"
        print(json.dumps(details, separators=(",", ":")), file=sys.stderr)
        raise SystemExit(1) from None
    finally:
        client.close()


if __name__ == "__main__":
    main()
