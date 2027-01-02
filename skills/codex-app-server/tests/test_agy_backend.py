"""agy backend tests: no tmux, agy or network needed."""
import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import agy_backend as agy

CONV = "11111111-2222-3333-4444-555555555555"


def user(i, text):
    return {"step_index": i, "type": "USER_INPUT", "status": "DONE",
            "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>"}


def model(i, text="", status="DONE", **extra):
    return {"step_index": i, "type": "PLANNER_RESPONSE", "status": status, "content": text, **extra}


def tool(i, status="DONE"):
    return {"step_index": i, "type": "GENERIC", "status": status}


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        patch = mock.patch.object(agy, "RUNTIME", self.root / "runtime")
        patch.start()
        self.addCleanup(patch.stop)


class OutcomeTests(Base):
    def test_outcomes(self):
        call = {"tool_calls": [{"name": "run_command"}]}
        cases = [
            ([user(0, "a"), model(1, **call), tool(2), model(3, "ok")], ("completed", "ok", None)),
            ([user(0, "a"), model(1, **call), tool(2, "CANCELED"), tool(3)], ("interrupted", "", None)),
            ([user(0, "a"), model(1, status="CANCELED")], ("interrupted", "", None)),
            ([user(0, "a"), model(1, status="ERROR", error="quota")], ("failed", "", "quota")),
            ([user(0, "a"), model(1, status="ERROR", error="x"), model(2, "ok")], ("completed", "ok", None)),
            ([user(0, "a"), model(1, "partial", **call), tool(2)], ("failed", "partial", "no_final_reply")),
            ([user(0, "/compact"), {"step_index": 1, "type": "CHECKPOINT", "status": "DONE"}], ("completed", "", None)),
            ([user(0, "a")], ("failed", "", "no_final_reply")),
        ]
        for rows, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(agy.outcome(rows), expected)

    def test_recorded_steer_stays_in_turn_and_other_input_ends_it(self):
        path = agy.steer_file(CONV)
        path.parent.mkdir(parents=True)
        path.write_text(agy.digest("change\n course") + "\n")
        rows = [user(0, "a"), user(1, "change\ncourse"), model(2, "steered"), user(3, "human"), model(4, "other")]
        part, later = agy.turn_rows(rows, CONV, 0)
        self.assertTrue(later)
        self.assertEqual(agy.outcome(part), ("completed", "steered", None))
        self.assertEqual(agy.turn_rows(rows, CONV, 2), (None, False))


class StateTests(Base):
    def state(self, *values):
        data = Path(tempfile.mkdtemp(dir=self.root))
        with contextlib.closing(sqlite3.connect(data / "conversation_summaries.db")) as db:
            db.execute("create table conversation_summaries(conversation_id,title,preview,status,not_fully_idle,"
                       "has_waiting_steps,parent_conversation_id,last_modified_time)")
            if values:
                db.execute("insert into conversation_summaries values(?,'','',?,?,?,'','')", (CONV, *values))
            db.commit()
        return agy.run_state(data, CONV)

    def test_states(self):
        self.assertEqual(self.state(), "running")
        self.assertEqual(self.state("CASCADE_RUN_STATUS_RUNNING", 1, 0), "running")
        self.assertEqual(self.state("CASCADE_RUN_STATUS_RUNNING", 1, 1), "needs_input")
        self.assertEqual(self.state("CASCADE_RUN_STATUS_IDLE", 1, 0), "background")
        self.assertEqual(self.state("CASCADE_RUN_STATUS_IDLE", 0, 0), "idle")

    def test_prompt_states(self):
        line = "─" * 20
        cases = [
            ("2 1 0 1", [line, "> placeholder hint", line], "empty"),
            ("7 1 0 1", [line, "> draft", line], "draft"),
            ("4 2 0 1", [line, "> two", "  ab", line], "draft"),
            ("0 2 0 0", [line, "Question 1/1", "> 1. A"], "none"),
            ("2 1 1 1", [line, ">", line], "copy_mode"),
        ]
        for info, rows, expected in cases:
            w = agy.Worker(1, "/h", "/s", "%1")
            w.tmux = lambda cmd, *a, **k: info if cmd == "display-message" else "\n".join(rows)
            with self.subTest(expected=expected):
                self.assertEqual(w.prompt(), expected)


class WaitTests(Base):
    def wait(self, states, alive=True, **kwargs):
        worker = mock.Mock(alive=lambda: alive, screen=lambda n: "screen")
        rows = [user(0, "a"), model(1, "ok")]
        states = iter(states)
        last = [None]

        def state(*_):
            last[0] = next(states, last[0])
            return last[0]
        with mock.patch.object(agy, "locate", lambda c: (self.root, worker)), \
                mock.patch.object(agy, "run_state", state), mock.patch.object(agy, "transcript", lambda *a: rows), \
                mock.patch.object(agy, "SETTLE", 0.05), mock.patch.object(agy.time, "sleep", lambda s: None):
            return agy.wait_any([(CONV, 0)], kwargs.pop("timeout", 2), **kwargs)

    def test_wait(self):
        self.assertEqual(self.wait(["running", "idle"])["status"], "completed")
        self.assertEqual(self.wait(["needs_input"])["screen"], "screen")
        gone = self.wait(["running"], alive=False)
        self.assertEqual((gone["status"], gone["workerExited"]), ("exited", True))
        self.assertEqual(self.wait(["background"], ignore_background=True)["status"], "completed")
        with self.assertRaises(agy.CommandError) as caught:
            self.wait(["background"], timeout=0.2)
        self.assertEqual(caught.exception.details["pairs"][0]["state"], "background")


class InputTests(Base):
    def call(self, func, state, queues=False):
        """Run one input command against a fake worker; returns (result or error, keys sent)."""
        keys, rows, screen, now = [], [user(0, "a"), model(1, "ok")], [""], [state]

        def tmux(cmd, *args, **_):
            if cmd == "send-keys":
                keys.append(args[-1])
                if args[-1] == "Enter" and queues:
                    screen[0] = "1 queued, alt+m to send"
                elif args[-1] in ("Enter", "M-m"):
                    rows.append(user(len(rows), "new"))
                    screen[0], now[0] = "", "running"
            return ""
        worker = mock.Mock(pane="%1", socket="/s", data=self.root, tmux=tmux,
                           conversation=lambda: CONV, screen=lambda n: screen[0], prompt=lambda: "empty")
        out = io.StringIO()
        with mock.patch.object(agy, "find_worker", lambda t: worker), \
                mock.patch.object(agy, "run_state", lambda *a: now[0]), \
                mock.patch.object(agy, "transcript", lambda *a: list(rows)), \
                mock.patch.object(agy, "type_text", lambda *a, **k: None), contextlib.redirect_stdout(out):
            try:
                result = func()
            except agy.CommandError as exc:
                return exc.details, keys
        return result or json.loads(out.getvalue()), keys

    def test_background_worker_takes_input(self):
        args = mock.Mock(thread_id=CONV, prompt="new", turn_id=0)
        for queues, keys in ((False, ["Enter"]), (True, ["Enter", "M-m"])):  # True: it woke up just before Enter
            with self.subTest(queues=queues):
                result, sent = self.call(lambda: agy.dispatch(CONV, "new"), "background", queues)
                self.assertEqual((result["turnId"], result["backgroundTasks"], sent), ("2", True, keys))
                result, sent = self.call(lambda: agy.cmd_steer(args), "background", queues)
                self.assertEqual((result["delivered"], sent), (True, keys))
        self.assertIn(agy.digest("new"), agy.steer_file(CONV).read_text())
        result, _ = self.call(lambda: agy.dispatch(CONV, "new"), "idle")
        self.assertNotIn("backgroundTasks", result)

    def test_refusals_send_no_keys(self):
        args = mock.Mock(thread_id=CONV, prompt="new", turn_id=None)
        cases = [
            (lambda: agy.dispatch(CONV, "new"), "running", "worker_busy"),
            (lambda: agy.dispatch(CONV, "new"), "needs_input", "worker_busy"),
            (lambda: agy.cmd_compact(args), "background", "worker_busy"),
            (lambda: agy.cmd_steer(args), "idle", "no_active_turn"),
            (lambda: agy.cmd_interrupt(args), "background", "no_active_turn"),
        ]
        for func, state, error in cases:
            with self.subTest(state=state, error=error):
                result, keys = self.call(func, state)
                self.assertEqual((result["error"], keys), (error, []))


class SshTests(Base):
    def run_main(self, argv, codes):
        calls = []

        def once(args, rest, prompt):
            calls.append((rest, prompt))
            return codes[len(calls) - 1]
        with mock.patch.object(agy, "ssh_once", once), mock.patch.object(agy.time, "sleep", lambda s: None), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exit_:
            agy.main(["--ssh", "u@h", *argv], lambda t: "--looks like an option")
        return calls, exit_.exception.code, err.getvalue()

    def test_wait_reattaches_but_send_never_repeats(self):
        calls, code, _ = self.run_main(["wait-any", CONV + "/0", "--timeout", "60"], [255, -9, 0])
        self.assertEqual((len(calls), code), (3, 0))
        calls, code, err = self.run_main(["send", CONV, "@/x", "--no-wait"], [255])
        self.assertEqual((len(calls), code, json.loads(err)["outcome"]), (1, 1, "uncertain"))
        self.assertEqual(calls[0][1], "--looks like an option")
        self.assertNotIn("--looks like an option", calls[0][0])


if __name__ == "__main__":
    unittest.main()
