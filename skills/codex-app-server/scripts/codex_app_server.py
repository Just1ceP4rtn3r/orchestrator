#!/usr/bin/env python3
"""Zero-dependency CLI client for local Codex app-server over Unix socket WebSocket."""
import argparse
import base64
import json
import os
import select
import socket
import struct
import sys
import time

DEFAULT_SOCKET = os.environ.get(
    "CODEX_APP_SERVER_SOCKET",
    os.path.expanduser("~/.codex/app-server-control/app-server-control.sock"),
)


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
        if not os.path.exists(self.sock_path):
            raise FileNotFoundError(
                f"Codex app-server socket not found at {self.sock_path}. "
                "Verify the Codex daemon is running or pass --socket."
            )
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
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
        self.sock.sendall(req)

        while b"\r\n\r\n" not in self.buf:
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
        if self.sock:
            try:
                self._ws_send_frame(0x8, b"")
            except Exception:
                pass
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

    def _read_exact(self, n, timeout=None):
        deadline = None if timeout is None else (time.monotonic() + timeout)
        while len(self.buf) < n:
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("Timed out waiting for WebSocket bytes")
                ready, _, _ = select.select([self.sock], [], [], min(rem, 1.0))
                if not ready:
                    continue
            chunk = self.sock.recv(max(4096, n - len(self.buf)))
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

    def _ws_recv_text(self, timeout=None):
        fragments = bytearray()
        while True:
            b1, b2 = self._read_exact(2, timeout=timeout)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2, timeout=timeout))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8, timeout=timeout))[0]
            mask_key = self._read_exact(4, timeout=timeout) if masked else None
            payload = self._read_exact(length, timeout=timeout) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x9:  # Ping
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

    def recv_json(self, timeout=None):
        return json.loads(self._ws_recv_text(timeout=timeout))

    def notify(self, method, params):
        self.send_json({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method, params, timeout=30.0):
        req_id = self.next_id
        self.next_id += 1
        self.send_json({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"Timed out waiting for RPC response to {method}")
            msg = self.recv_json(timeout=rem)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"RPC {method} error: {json.dumps(msg['error'], ensure_ascii=False)}")
                return msg.get("result")
            self.notifications.append(msg)


def load_text(arg: str) -> str:
    if arg.startswith("@"):
        with open(arg[1:], "r", encoding="utf-8") as f:
            return f.read()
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


def _resolve_active_turn_id(client: AppServerClient, thread_id: str):
    turns = client.request("thread/turns/list", {"threadId": thread_id, "limit": 5}).get("data", [])
    for turn in reversed(turns):
        if turn.get("status") == "inProgress":
            return turn.get("id")
    return turns[-1].get("id") if turns else None


def _read_latest_reply(client: AppServerClient, thread_id: str, turn_id=None):
    turns = client.request("thread/turns/list", {"threadId": thread_id, "limit": 5}).get("data", [])
    target = None
    if turn_id:
        for t in reversed(turns):
            if t.get("id") == turn_id:
                target = t
                break
    if target is None and turns:
        target = turns[-1]
    tid = (target or {}).get("id") or turn_id
    items = client.request("thread/items/list", {"threadId": thread_id, "turnId": tid}).get("data", []) if tid else []
    msgs = [_extract_item_text(it) for it in items if it.get("type") == "agentMessage"]
    return {
        "threadId": thread_id,
        "turnId": tid,
        "status": (target or {}).get("status") or "completed",
        "error": (target or {}).get("error"),
        "reply": msgs[-1] if msgs else "",
    }


def _wait_for_turn_completion(client: AppServerClient, thread_id: str, turn_id=None, timeout=600.0, stream_deltas=False):
    deadline = time.monotonic() + timeout
    deltas = []
    final_messages = []
    completed_turn = None

    queue = list(client.notifications)
    client.notifications.clear()

    while True:
        if queue:
            msg = queue.pop(0)
        else:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"Timed out after {timeout}s waiting for turn/completed on {thread_id}")
            msg = client.recv_json(timeout=rem)

        method = msg.get("method")
        params = msg.get("params") or {}
        if params.get("threadId") and params.get("threadId") != thread_id:
            continue

        if method == "turn/started":
            t = params.get("turn") or {}
            if turn_id is None and t.get("id"):
                turn_id = t["id"]
        elif method == "item/agentMessage/delta":
            delta = params.get("delta") or ""
            deltas.append(delta)
            if stream_deltas:
                sys.stderr.write(delta)
                sys.stderr.flush()
        elif method == "item/completed":
            item = params.get("item") or {}
            if item.get("type") == "agentMessage":
                txt = _extract_item_text(item)
                if txt:
                    final_messages.append(txt)
        elif method == "turn/completed":
            t = params.get("turn") or {}
            if turn_id is None or t.get("id") == turn_id or params.get("turnId") == turn_id:
                completed_turn = t
                break
        elif method == "thread/status/changed":
            st = params.get("status") or {}
            if st.get("type") == "systemError":
                raise RuntimeError(f"Thread entered systemError: {json.dumps(st, ensure_ascii=False)}")

    reply = final_messages[-1] if final_messages else "".join(deltas)
    return {
        "threadId": thread_id,
        "turnId": (completed_turn or {}).get("id") or turn_id,
        "status": (completed_turn or {}).get("status"),
        "error": (completed_turn or {}).get("error"),
        "reply": reply,
    }


def _poll_until_idle(client: AppServerClient, thread_id: str, turn_id=None, timeout=600.0, stream_deltas=False):
    """Fallback when a brand-new 0-turn thread had no rollout file yet during initial thread/resume."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            client.request("thread/resume", {"threadId": thread_id, "excludeTurns": True})
            st = (client.request("thread/read", {"threadId": thread_id}).get("thread") or {}).get("status") or {}
            if st.get("type") == "idle":
                break
            return _wait_for_turn_completion(
                client,
                thread_id,
                turn_id=turn_id,
                timeout=max(5.0, deadline - time.monotonic()),
                stream_deltas=stream_deltas,
            )
        except Exception:
            pass
        st = (client.request("thread/read", {"threadId": thread_id}).get("thread") or {}).get("status") or {}
        if st.get("type") == "idle":
            break
        time.sleep(1.0)
    return _read_latest_reply(client, thread_id, turn_id=turn_id)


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
        latest = _read_latest_reply(client, args.thread_id, turn_id=turn_list[-1].get("id"))
    print(json.dumps({"thread": meta.get("thread"), "turns": turn_list, "latest": latest}, ensure_ascii=False, indent=2))


def cmd_start(client: AppServerClient, args):
    params = {}
    if args.cwd:
        params["cwd"] = os.path.abspath(args.cwd)
    if args.model:
        params["model"] = args.model
    res = client.request("thread/start", params)
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_send(client: AppServerClient, args):
    prompt = load_text(args.prompt)
    subscribed = _subscribe_thread(client, args.thread_id)
    client.notifications.clear()

    turn_params = {
        "threadId": args.thread_id,
        "input": [{"type": "text", "text": prompt}],
    }
    if args.cwd:
        turn_params["cwd"] = os.path.abspath(args.cwd)

    start_res = client.request("turn/start", turn_params)
    turn_id = (start_res.get("turn") or {}).get("id") if isinstance(start_res, dict) else None

    if args.no_wait:
        print(json.dumps({"threadId": args.thread_id, "turnId": turn_id, "started": True}, ensure_ascii=False))
        return

    if subscribed:
        result = _wait_for_turn_completion(
            client, args.thread_id, turn_id=turn_id, timeout=args.timeout, stream_deltas=args.stream
        )
    else:
        result = _poll_until_idle(
            client, args.thread_id, turn_id=turn_id, timeout=args.timeout, stream_deltas=args.stream
        )

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(result["reply"])
    if result.get("status") not in (None, "completed"):
        sys.exit(2)


def cmd_wait(client: AppServerClient, args):
    subscribed = _subscribe_thread(client, args.thread_id)
    st = (client.request("thread/read", {"threadId": args.thread_id}).get("thread") or {}).get("status") or {}
    if st.get("type") == "idle":
        result = _read_latest_reply(client, args.thread_id, turn_id=args.turn_id)
    elif subscribed:
        result = _wait_for_turn_completion(
            client, args.thread_id, turn_id=args.turn_id, timeout=args.timeout, stream_deltas=args.stream
        )
    else:
        result = _poll_until_idle(
            client, args.thread_id, turn_id=args.turn_id, timeout=args.timeout, stream_deltas=args.stream
        )

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(result["reply"])
    if result.get("status") not in (None, "completed"):
        sys.exit(2)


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


def main():
    parser = argparse.ArgumentParser(description="Control local Codex sessions via app-server Unix socket")
    parser.add_argument("--socket", default=DEFAULT_SOCKET, help="Path to Codex app-server Unix socket")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List loaded and recent threads")
    p_list.add_argument("--limit", type=int, default=15)

    p_read = sub.add_parser("read", help="Read thread metadata, recent turns, and latest reply")
    p_read.add_argument("thread_id")
    p_read.add_argument("--turns", type=int, default=3)

    p_start = sub.add_parser("start", help="Start a brand-new Codex thread")
    p_start.add_argument("--cwd", help="Working directory for the new thread")
    p_start.add_argument("--model", help="Optional model override")

    p_send = sub.add_parser("send", help="Subscribe to a thread, start a turn, and collect the reply")
    p_send.add_argument("thread_id")
    p_send.add_argument("prompt", help="Prompt text or @/path/to/file")
    p_send.add_argument("--cwd", help="Optional cwd override for this turn")
    p_send.add_argument("--timeout", type=float, default=600.0)
    p_send.add_argument("--no-wait", action="store_true")
    p_send.add_argument("--stream", action="store_true", help="Stream delta chunks to stderr")
    p_send.add_argument("--json", action="store_true", help="Output structured JSON")

    p_wait = sub.add_parser("wait", help="Wait for an active turn on a thread to complete")
    p_wait.add_argument("thread_id")
    p_wait.add_argument("--turn-id", help="Optional expected turnId")
    p_wait.add_argument("--timeout", type=float, default=600.0)
    p_wait.add_argument("--stream", action="store_true")
    p_wait.add_argument("--json", action="store_true")

    p_steer = sub.add_parser("steer", help="Send mid-turn guidance to an active turn")
    p_steer.add_argument("thread_id")
    p_steer.add_argument("prompt", help="Steering text or @/path/to/file")
    p_steer.add_argument("--turn-id", help="Optional expectedTurnId (auto-resolved if omitted)")

    p_int = sub.add_parser("interrupt", help="Interrupt an active turn")
    p_int.add_argument("thread_id")
    p_int.add_argument("--turn-id", help="Optional turnId (auto-resolved if omitted)")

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
            "steer": cmd_steer,
            "interrupt": cmd_interrupt,
        }
        handlers[args.cmd](client, args)
    finally:
        client.close()


if __name__ == "__main__":
    main()
