#!/usr/bin/env python3
"""agy (Antigravity CLI) backend for codex_app_server.py.

Drives interactive agy sessions in tmux and reads their run state from the
files agy keeps on disk. Self-contained: with --ssh the source is streamed to
the remote host's python3, so nothing is installed there.
"""
import argparse
import contextlib
import fcntl
import glob
import hashlib
import json
import math
import os
import re
import select
import shlex
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

DATA = ".gemini/antigravity-cli"
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
RUNTIME = Path(os.environ.get("AGY_WORKER_DIR", "/tmp/agent-work/codex-app-server/agy"))
REPLY_CAP = 1500
SETTLE = 2.0
REMOTE = False


class CommandError(RuntimeError):
    def __init__(self, code, **details):
        super().__init__(code)
        self.details = {"error": code, **details}


# ---------- discovery ----------

class Worker:
    def __init__(self, pid, home, tmux_socket, pane):
        self.pid, self.home, self.socket, self.pane = pid, home, tmux_socket, pane

    @property
    def data(self):
        return Path(self.home) / DATA

    def tmux(self, *args, data=None):
        return subprocess.run(["tmux", "-S", self.socket, *args], input=data, check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, errors="replace", timeout=10).stdout

    def conversation(self):
        """The conversation this process holds open, from its presence lock."""
        found = set()
        for fd in glob.glob(f"/proc/{self.pid}/fd/*"):
            with contextlib.suppress(OSError):
                match = re.search(rf"/presence/({UUID})\.lock$", os.readlink(fd))
                if match:
                    found.add(match[1])
        if len(found) > 1:
            top = {c for c in found if not (summary(self.data, c) or {}).get("parent_conversation_id")}
            found = top or found
        return sorted(found)[0] if len(found) == 1 else None

    def alive(self):
        try:
            return Path(f"/proc/{self.pid}/comm").read_text().strip() == "agy"
        except OSError:
            return False

    def screen(self, lines=20):
        text = self.tmux("capture-pane", "-p", "-J", "-t", self.pane)
        return "\n".join([l.rstrip() for l in text.splitlines() if l.strip()][-lines:])

    def prompt(self):
        """(state, screen): empty, draft, copy_mode, or none when no input box has focus."""
        x, y, mode, shown = self.tmux("display-message", "-p", "-t", self.pane,
                                      "#{cursor_x} #{cursor_y} #{pane_in_mode} #{cursor_flag}").split()
        rows = self.tmux("capture-pane", "-p", "-t", self.pane).splitlines()
        if mode != "0":
            return "copy_mode"
        row = rows[int(y)] if int(y) < len(rows) else ""
        # The placeholder hint is drawn after the cursor, a draft before it.
        if shown == "1" and row.startswith(">") and int(x) <= 2:
            return "empty"
        divider = next((i for i in range(min(int(y), len(rows) - 1), -1, -1)
                        if rows[i].startswith("───")), None)
        if shown == "1" and divider is not None and divider + 1 < len(rows) and rows[divider + 1].startswith(">"):
            return "draft"
        return "none"


def workers():
    out = []
    for proc in glob.glob("/proc/[0-9]*"):
        try:
            if Path(proc, "comm").read_text().strip() != "agy":
                continue
            env = dict(e.split("=", 1) for e in os.fsdecode(Path(proc, "environ").read_bytes()).split("\0") if "=" in e)
            tty = os.readlink(proc + "/fd/0")
        except OSError:
            continue
        if not all(env.get(k) for k in ("HOME", "TMUX", "TMUX_PANE")):
            continue
        w = Worker(int(proc[6:]), env["HOME"], env["TMUX"].split(",")[0], env["TMUX_PANE"])
        try:
            # An agy started by another program inside the pane is not a worker.
            if w.tmux("display-message", "-p", "-t", w.pane, "#{pane_tty}").strip() != tty:
                continue
        except (subprocess.SubprocessError, OSError):
            continue
        out.append(w)
    return sorted(out, key=lambda w: w.pid)


def find_worker(target):
    if target.startswith("%"):
        hits = [w for w in workers() if w.pane == target]
    else:
        hits = [w for w in workers() if w.conversation() == target]
    if len(hits) != 1:
        raise CommandError("worker_not_found" if not hits else "worker_ambiguous", threadId=target,
                           dispatched=False)
    return hits[0]


# ---------- state on disk ----------

def summary(data, conv):
    path = data / "conversation_summaries.db"
    for _ in range(5):
        try:
            with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)) as db:
                db.row_factory = sqlite3.Row
                row = db.execute("select conversation_id,title,preview,status,not_fully_idle,has_waiting_steps,"
                                 "parent_conversation_id,last_modified_time from conversation_summaries "
                                 "where conversation_id=?", (conv,)).fetchone()
                return dict(row) if row else None
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc):
                raise CommandError("state_unreadable", threadId=conv, cause=str(exc)) from None
            time.sleep(0.2)
    raise CommandError("state_unreadable", threadId=conv, cause="database locked")


def run_state(data, conv):
    row = summary(data, conv)
    if row is None:
        return "running"  # a first turn appears in the summary after about a second
    if row["has_waiting_steps"]:
        return "needs_input"
    if row["status"] != "CASCADE_RUN_STATUS_IDLE":
        return "running"
    return "background" if row["not_fully_idle"] else "idle"


def transcript(data, conv):
    logs = data / "brain" / conv / ".system_generated/logs"
    path = logs / "transcript_full.jsonl"
    if not path.exists():
        path = logs / "transcript.jsonl"
    steps = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                with contextlib.suppress(ValueError, KeyError):  # a line still being written
                    row = json.loads(line)
                    steps[row["step_index"]] = row
    except FileNotFoundError:
        pass
    return [steps[i] for i in sorted(steps)]


def is_input(row):
    return row.get("type") == "USER_INPUT"


def input_text(row):
    text = row.get("content") or ""
    match = re.search(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", text, re.S)
    return match[1] if match else text


def digest(text):
    return hashlib.sha256("".join(text.split()).encode()).hexdigest()


def steer_file(conv):
    return RUNTIME / "steers" / conv


def turn_rows(rows, conv, turn):
    """Rows of one turn. Recorded steers belong to it; any other input starts a new turn."""
    try:
        steers = set(steer_file(conv).read_text().split())
    except OSError:
        steers = set()
    if not any(is_input(r) and r["step_index"] == turn for r in rows):
        return None, False
    out = []
    for row in rows:
        if row["step_index"] < turn:
            continue
        if row["step_index"] > turn and is_input(row) and digest(input_text(row)) not in steers:
            return out, True
        out.append(row)
    return out, False


def outcome(rows):
    """(status, reply, error) of a turn that has stopped."""
    reply, status, error = "", None, None
    for row in rows:
        kind, state = row.get("type"), row.get("status")
        if state == "CANCELED":
            status, error = "interrupted", None
        elif kind == "PLANNER_RESPONSE" and state == "DONE":
            if row.get("content"):
                reply = row["content"]
            status, error = ("completed", None) if row.get("content") and not row.get("tool_calls") else (status, error)
        elif kind == "ERROR_MESSAGE" or (kind == "PLANNER_RESPONSE" and state == "ERROR"):
            status, error = "failed", row.get("error") or row.get("content")
        elif kind == "CHECKPOINT" and len(rows) <= 2:
            status, error = "completed", None  # /compact
        elif is_input(row):
            status, error = None, None
    if status is None:
        status, error = "failed", "no_final_reply"
    return status, reply, error


# ---------- waiting ----------

def client_gone():
    return REMOTE and select.select([sys.stdin], [], [], 0)[0] and not sys.stdin.buffer.read1(1)


def locate(conv):
    """Data directory of a conversation, whether or not a process holds it."""
    for w in workers():
        if w.conversation() == conv:
            return w.data, w
    home = Path.home()
    for base in [home, *sorted(home.glob(".agy*"))]:
        if (base / DATA / "conversations" / f"{conv}.db").exists():
            return base / DATA, None
    raise CommandError("thread_not_found", threadId=conv)


def wait_any(pairs, timeout, ignore_background=False):
    deadline = time.monotonic() + timeout
    watched = []
    for conv, turn in pairs:
        data, worker = locate(conv)
        if turn is None:
            inputs = [r["step_index"] for r in transcript(data, conv) if is_input(r)]
            if not inputs:
                raise CommandError("turn_not_found", threadId=conv, turnId=None)
            turn = inputs[-1]
        watched.append({"conv": conv, "turn": turn, "data": data, "worker": worker, "since": None, "last": None})
    while True:
        for w in watched:
            state = run_state(w["data"], w["conv"])
            if ignore_background and state == "background":
                state = "idle"
            if state in ("running", "background") and not (w["worker"] and w["worker"].alive()):
                state = "exited"
            now = time.monotonic()
            if state != w["last"]:
                w["last"], w["since"] = state, now
            if state not in ("idle", "needs_input", "exited") or now - w["since"] < SETTLE:
                continue
            rows, later = turn_rows(transcript(w["data"], w["conv"]), w["conv"], w["turn"])
            if rows is None:
                raise CommandError("turn_not_found", threadId=w["conv"], turnId=str(w["turn"]))
            result = {"threadId": w["conv"], "turnId": str(w["turn"])}
            status, reply, error = outcome(rows)
            if state != "idle" and not later:
                status, error = state, None
            result.update(status=status, error=error, reply=reply)
            if later:
                result["laterInput"] = True
            if not (w["worker"] and w["worker"].alive()):
                result["workerExited"] = True
            if state == "needs_input" and w["worker"]:
                result["screen"] = w["worker"].screen(16)
            return result
        if client_gone():
            raise SystemExit(1)
        if time.monotonic() >= deadline:
            raise CommandError("wait_timeout", interrupted=False, pairs=[
                {"threadId": w["conv"], "turnId": str(w["turn"]), "state": w["last"]} for w in watched])
        time.sleep(0.5)


def print_result(result, args):
    if not getattr(args, "full", False) and len(result["reply"]) > REPLY_CAP:
        result["reply"], result["truncated"] = result["reply"][:REPLY_CAP], True
    emit(result) if args.json else print(result["reply"] or json.dumps(result, ensure_ascii=False))
    if result["status"] != "completed":
        raise SystemExit(2)


def emit(obj, indent=None):
    print(json.dumps(obj, ensure_ascii=False, indent=indent, separators=None if indent else (",", ":")), flush=True)


# ---------- input ----------

@contextlib.contextmanager
def pane_lock(w):
    (RUNTIME / "locks").mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(RUNTIME / "locks" / digest(w.socket + w.pane), "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CommandError("pane_locked", pane=w.pane, dispatched=False) from None
        yield


def until(check, seconds, step=0.15):
    end = time.monotonic() + seconds
    while True:
        value = check()
        if value or time.monotonic() >= end:
            return value
        time.sleep(step)


def type_text(w, text, **ids):
    """Paste text into an empty input box. Never touches a draft someone else typed."""
    state = until(lambda: w.prompt() == "empty", 3) and "empty" or w.prompt()
    if state != "empty":
        raise CommandError("input_not_ready", **ids, pane=w.pane, prompt=state, dispatched=False,
                           screen=w.screen(8))
    buffer = "agy-" + uuid.uuid4().hex
    w.tmux("load-buffer", "-b", buffer, "-", data=text)
    w.tmux("paste-buffer", "-p", "-d", "-b", buffer, "-t", w.pane)
    if not until(lambda: w.prompt() == "draft", 5):
        raise CommandError("paste_unconfirmed", **ids, pane=w.pane, dispatched=False, screen=w.screen(8))
    time.sleep(0.3)


def write_journal(path, record):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    with open(temp, "w") as f:
        json.dump(record, f, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def deliver_queued(w):
    """Enter only queues while a turn runs; alt+m delivers at the next step."""
    if "alt+m to send" not in w.screen(12):
        return False
    w.tmux("send-keys", "-t", w.pane, "M-m")
    return True


def dispatch(target, text, ready=("idle", "background")):
    """Start a turn. With only background tasks left, agy takes input at once and keeps them running."""
    if text.lstrip().startswith("!"):
        raise CommandError("shell_mode_prompt", threadId=target, dispatched=False)
    w = find_worker(target)
    with pane_lock(w):
        conv, state = w.conversation(), "idle"
        if conv:
            state = run_state(w.data, conv)
            if state not in ready:
                raise CommandError("worker_busy", threadId=conv, state=state, dispatched=False)
        elif not target.startswith("%"):
            raise CommandError("worker_not_found", threadId=target, dispatched=False)
        before = max((r["step_index"] for r in transcript(w.data, conv)), default=-1) if conv else -1
        path = RUNTIME / "dispatch" / (uuid.uuid4().hex + ".json")
        record = {"threadId": conv, "pane": w.pane, "turnId": None, "status": "dispatching"}
        type_text(w, text, threadId=conv or target)
        write_journal(path, record)
        w.tmux("send-keys", "-t", w.pane, "Enter")

        queued = []

        def started():
            # A background task may have woken the worker between the check and Enter.
            if state == "background" and not queued and deliver_queued(w):
                queued.append(True)
            current = conv or w.conversation()
            if current:
                for row in transcript(w.data, current):
                    if is_input(row) and row["step_index"] > before:
                        return current, row["step_index"]
        hit = until(started, 20)
        if not hit:
            write_journal(path, dict(record, status="uncertain"))
            raise CommandError("dispatch_uncertain", threadId=conv or target, journal=str(path), screen=w.screen(10))
        write_journal(path, dict(record, threadId=hit[0], turnId=str(hit[1]), status="started"))
        # Wait for the summary to change so an immediate wait cannot see the previous turn's state.
        until(lambda: run_state(w.data, hit[0]) != state, 3)
        result = {"threadId": hit[0], "journal": str(path), "turnId": str(hit[1]), "started": True}
        return {**result, "backgroundTasks": True} if state == "background" else result


# ---------- commands ----------

def cmd_list(args):
    out = []
    for w in workers():
        conv = w.conversation()
        row = summary(w.data, conv) if conv else None
        place = w.tmux("display-message", "-p", "-t", w.pane, "#{session_name}:#{window_index}.#{pane_index}").strip()
        out.append({"id": conv or w.pane, "status": run_state(w.data, conv) if conv else "new",
                    "pane": w.pane, "tmux": place, "tmuxSocket": w.socket, "home": w.home, "pid": w.pid,
                    "cwd": os.readlink(f"/proc/{w.pid}/cwd"), "input": w.prompt(),
                    "name": (row or {}).get("title"), "preview": ((row or {}).get("preview") or "")[:80],
                    "updated": (row or {}).get("last_modified_time")})
    emit({"loaded": out}, 2)


def cmd_read(args):
    data, worker = locate(args.thread_id)
    rows = transcript(data, args.thread_id)
    turns = [r["step_index"] for r in rows if is_input(r)][-args.turns:]
    out = []
    for turn in turns:
        part, later = turn_rows(rows, args.thread_id, turn)
        status, reply, error = outcome(part)
        out.append({"turnId": str(turn), "input": input_text(part[0])[:300], "status": status,
                    "error": error, "reply": reply})
    state = run_state(data, args.thread_id)
    if out and state != "idle":
        out[-1].update(status=state, error=None)
    emit({"threadId": args.thread_id, "status": state, "pane": worker and worker.pane, "turns": out}, 2)


def cmd_screen(args):
    print(find_worker(args.thread_id).screen(args.lines))


def cmd_send(args):
    result = dispatch(args.thread_id, args.prompt)
    if args.no_wait:
        return emit(result)
    try:
        print_result(wait_any([(result["threadId"], int(result["turnId"]))], args.timeout), args)
    except CommandError as exc:
        exc.details["journal"] = result["journal"]
        raise


def cmd_wait(args):
    print_result(wait_any([(args.thread_id, args.turn_id)], args.timeout, args.ignore_background), args)


def cmd_wait_any(args):
    print_result(wait_any(args.pairs, args.timeout, args.ignore_background), args)


def active(args):
    w = find_worker(args.thread_id)
    conv = w.conversation()
    return w, conv, run_state(w.data, conv) if conv else "new"


def cmd_steer(args):
    w, conv, state = active(args)
    if state not in ("running", "background"):
        raise CommandError("no_active_turn", threadId=conv, state=state, dispatched=False)
    if args.prompt.lstrip().startswith(("!", "/")):
        raise CommandError("command_prompt", threadId=conv, dispatched=False)
    with pane_lock(w):
        rows = transcript(w.data, conv)
        if args.turn_id is not None and turn_rows(rows, conv, args.turn_id)[1]:
            raise CommandError("turn_not_active", threadId=conv, turnId=str(args.turn_id), dispatched=False)
        before = max((r["step_index"] for r in rows), default=-1)
        type_text(w, args.prompt, threadId=conv)
        steer_file(conv).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(steer_file(conv), "a") as f:
            f.write(digest(args.prompt) + "\n")
        w.tmux("send-keys", "-t", w.pane, "Enter")

        def delivered():
            return any(is_input(r) and r["step_index"] > before for r in transcript(w.data, conv))
        # With only background tasks left, Enter delivers at once and nothing is queued.
        until(lambda: delivered() or deliver_queued(w), 2)
        seen = until(delivered, 5)
        if seen and state == "background":
            until(lambda: run_state(w.data, conv) != state, 3)
        emit({"threadId": conv, "steered": True, "delivered": bool(seen)})


def cmd_interrupt(args):
    w, conv, state = active(args)
    if state not in ("running", "needs_input"):
        # Escape does not stop background tasks; it arms agy's rewind instead.
        hint = {"hint": "only background tasks are left; steer the worker to stop them"} if state == "background" else {}
        raise CommandError("no_active_turn", threadId=conv, state=state, **hint)
    if args.turn_id is not None and turn_rows(transcript(w.data, conv), conv, args.turn_id)[1]:
        raise CommandError("turn_not_active", threadId=conv, turnId=str(args.turn_id))
    if w.prompt() == "copy_mode":
        raise CommandError("input_not_ready", threadId=conv, prompt="copy_mode")
    w.tmux("send-keys", "-t", w.pane, "Escape")
    until(lambda: run_state(w.data, conv) in ("idle", "background"), 6)
    state = run_state(w.data, conv)
    emit({"threadId": conv, "interrupted": state in ("idle", "background"), "state": state})


def cmd_answer(args):
    w, conv, state = active(args)
    if state != "needs_input":
        raise CommandError("no_question", threadId=conv, state=state)
    if w.prompt() == "copy_mode":
        raise CommandError("input_not_ready", threadId=conv, prompt="copy_mode")
    w.tmux("send-keys", "-t", w.pane, str(args.option))
    until(lambda: run_state(w.data, conv) != "needs_input", 4)
    emit({"threadId": conv, "state": run_state(w.data, conv), "screen": w.screen(10)})


def cmd_compact(args):
    emit({**dispatch(args.thread_id, "/compact", ready=("idle",)), "compactStarted": True})


def cmd_start(args):
    cwd = os.path.abspath(os.path.expanduser(args.cwd))
    if not os.path.isdir(cwd):
        raise CommandError("cwd_not_found", cwd=cwd)
    shell = os.environ.get("SHELL", "sh")
    # An interactive shell, so profile functions such as agy2 resolve.
    command = shlex.join([shell, "-ic", args.command])
    base = ["tmux", *(["-S", args.tmux_socket] if args.tmux_socket else [])]
    target = ["new-window", "-d", "-t", args.tmux_session + ":"] if args.tmux_session else ["new-session", "-d"]
    pane = subprocess.run([*base, *target, "-P", "-F", "#{pane_id}", "-c", cwd, command], check=True,
                          stdout=subprocess.PIPE, text=True).stdout.strip()

    def ready():
        for w in workers():
            if w.pane == pane:
                text = w.screen()
                if w.prompt() == "empty" or "Do you trust" in text:
                    return w, text
    hit = until(ready, 40, 0.5)
    if not hit:
        raise CommandError("start_unconfirmed", pane=pane)
    w, text = hit
    emit({"id": w.conversation() or pane, "pane": pane, "home": w.home,
          "status": "needs_trust" if "Do you trust" in text else "new"})


# ---------- entry ----------

def target_arg(value):
    if not re.fullmatch(rf"{UUID}|%\d+", value):
        raise argparse.ArgumentTypeError(f"expected a conversation UUID or %pane, got {value!r}")
    return value


def conv_arg(value):
    if not re.fullmatch(UUID, value):
        raise argparse.ArgumentTypeError(f"expected a conversation UUID, got {value!r}")
    return value


def pair_arg(value):
    conv, _, turn = value.partition("/")
    if not turn.isdecimal():
        raise argparse.ArgumentTypeError(f"expected THREAD/TURN, got {value!r}")
    return conv_arg(conv), int(turn)


def timeout_arg(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("timeout must be finite and positive")
    return seconds


def build_parser():
    parser = argparse.ArgumentParser(prog="codex_app_server.py --agy", description="Control agy workers in tmux")
    parser.add_argument("--ssh", metavar="USER@HOST", help="Host the workers run on (default: this one)")
    parser.add_argument("--ssh-port", type=int)
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add(name, handler, help, target=target_arg):
        p = sub.add_parser(name, help=help)
        p.set_defaults(handler=handler)
        if target:
            p.add_argument("thread_id", type=target)
        return p

    def waits(p, default):
        p.add_argument("--timeout", type=timeout_arg, default=default)
        p.add_argument("--json", action="store_true")
        p.add_argument("--full", action="store_true", help="Return the entire final reply")
        p.add_argument("--ignore-background", action="store_true",
                       help="Finish even if the worker left a background task running, such as a dev server")

    add("list", cmd_list, "List agy workers in tmux", None)
    add("read", cmd_read, "Recent turns and replies", conv_arg).add_argument("--turns", type=int, default=3)
    add("screen", cmd_screen, "Show the worker's pane").add_argument("--lines", type=int, default=30)
    p = add("send", cmd_send, "Start a turn on a worker that is idle or has only background tasks left")
    p.add_argument("prompt")
    p.add_argument("--no-wait", action="store_true")
    p.add_argument("--timeout", type=timeout_arg, default=600.0)
    p.add_argument("--json", action="store_true")
    p = add("wait", cmd_wait, "Wait for a turn (default: the latest)", conv_arg)
    p.add_argument("--turn-id", type=int)
    waits(p, 600.0)
    p = add("wait-any", cmd_wait_any, "Wait for any THREAD/TURN pair", None)
    p.add_argument("pairs", nargs="+", type=pair_arg)
    waits(p, 600.0)
    p = add("steer", cmd_steer, "Add guidance to the current turn, also while it waits on background tasks")
    p.add_argument("prompt")
    p.add_argument("--turn-id", type=int)
    add("interrupt", cmd_interrupt, "Interrupt the running turn").add_argument("--turn-id", type=int)
    add("answer", cmd_answer, "Pick an option in a question or approval").add_argument(
        "--option", type=int, choices=range(1, 10), required=True)
    add("compact", cmd_compact, "Compact an idle worker's context")
    p = add("start", cmd_start, "Open a new worker in tmux", None)
    p.add_argument("--cwd", required=True)
    p.add_argument("--command", default="agy", help="Shell command or function, such as agy2")
    p.add_argument("--tmux-socket", help="tmux server socket path (default: the user's default server)")
    p.add_argument("--tmux-session", help="Existing session for the new window (default: new session)")
    return parser


def execute(argv, prompt=None):
    args = build_parser().parse_args(argv)
    if prompt is not None:
        args.prompt = prompt
    try:
        args.handler(args)
    except CommandError as exc:
        print(json.dumps(exc.details, ensure_ascii=False, separators=(",", ":")), file=sys.stderr)
        raise SystemExit(1) from None
    except (subprocess.SubprocessError, OSError, KeyboardInterrupt) as exc:
        detail = {"error": type(exc).__name__, "command": args.cmd, "cause": str(getattr(exc, "stderr", None) or exc)[:300]}
        if args.cmd in ("send", "compact", "steer", "start"):
            detail["outcome"] = "uncertain"
        print(json.dumps(detail, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1) from None


BOOT = ("import sys,json;d=json.loads(sys.stdin.buffer.readline());"
        "g={'__name__':'agy_backend'};exec(compile(d['src'],'agy_backend.py','exec'),g);"
        "g['REMOTE']=True;g['execute'](d['argv'],d['prompt'])")


def ssh_once(args, argv, prompt):
    command = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
               "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]
    if args.ssh_port:
        command += ["-p", str(args.ssh_port)]
    child = subprocess.Popen([*command, "--", args.ssh, "python3 -B -c " + shlex.quote(BOOT)], stdin=subprocess.PIPE)
    try:
        with contextlib.suppress(BrokenPipeError):
            child.stdin.write(json.dumps({"src": Path(__file__).read_text(), "argv": argv, "prompt": prompt}).encode() + b"\n")
            child.stdin.flush()  # stays open: EOF tells a remote waiter to stop
        return child.wait()
    finally:
        with contextlib.suppress(OSError):
            child.stdin.close()
        if child.poll() is None:
            child.terminate()
            child.wait()


def main(argv, load_text):
    args = build_parser().parse_args(argv)
    prompt = None
    if hasattr(args, "prompt"):
        prompt = load_text(args.prompt)  # briefs are local files, also with --ssh
        # Carry the text beside argv, so its content is never parsed as an option.
        argv = ["@" if a == args.prompt else a for a in argv]
    if not args.ssh:
        return execute(argv, prompt)
    # Drop the ssh options; the remote side runs as a local call.
    index = argv.index(args.cmd)
    rest = argv[index:]
    waiting = args.cmd in ("wait", "wait-any")
    deadline = time.monotonic() + getattr(args, "timeout", 0)
    while True:
        attempt = rest
        if waiting:
            attempt = [*rest, "--timeout", str(max(1.0, deadline - time.monotonic()))]
        code = ssh_once(args, attempt, prompt)
        # 255 is a lost connection. Waiting is read-only, so reattach; never repeat a dispatch.
        code = 255 if code < 0 else code
        if code != 255 or not waiting or time.monotonic() >= deadline:
            if code == 255:
                print(json.dumps({"error": "ssh_failed", "command": args.cmd,
                                  "outcome": "uncertain" if hasattr(args, "prompt") else "none"}), file=sys.stderr)
            raise SystemExit(1 if code == 255 else code)
        time.sleep(min(15, max(0, deadline - time.monotonic())))
