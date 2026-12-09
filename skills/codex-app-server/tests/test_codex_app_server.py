import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import codex_app_server as app


def page(data, cursor=None):
    return {"data": data, "nextCursor": cursor}


def message(turn, phase, text):
    return {"turnId": turn, "item": {"type": "agentMessage", "phase": phase, "text": text}}


def journal_scratch():
    root = Path(os.environ.get("TEST_SCRATCH", "/tmp/agent-work/codex-app-server/test/cache"))
    root.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=root)


class ReadTests(unittest.TestCase):
    def test_exact_paginated_reply_uses_final_phase(self):
        client = Mock()
        client.request.side_effect = [
            page([{"id": "newer", "status": "inProgress"}], "turn-page"),
            page([{"id": "wanted", "status": "completed"}]),
            page([message("wanted", "commentary", "progress")], "items-page"),
            page([message("wanted", "final_answer", "answer"),
                  message("other", "final_answer", "unrelated"),
                  message("wanted", "commentary", "later commentary")]),
        ]
        result = app._read_latest_reply(client, "thread", "wanted")
        self.assertEqual((result["reply"], result["phase"]), ("answer", "final_answer"))
        self.assertEqual(client.request.call_args_list[1].args[1]["cursor"], "turn-page")
        self.assertEqual(client.request.call_args_list[3].args[1]["cursor"], "items-page")

    def test_missing_exact_turn_does_not_fall_back(self):
        client = Mock()
        client.request.return_value = page([{"id": "other", "status": "completed"}])
        with self.assertRaises(app.CommandError) as caught:
            app.find_turn(client, "thread", "missing")
        self.assertEqual(caught.exception.details["turnId"], "missing")

    def test_nonterminal_wake_rejected(self):
        with patch.object(app, "find_turn"), patch.object(app.mqtt_bus, "wait"), patch.object(
            app, "_read_latest_reply", return_value={"status": "inProgress"}
        ):
            with self.assertRaisesRegex(app.CommandError, "turn_not_terminal"):
                app._wait_for_turn_completion(Mock(), "thread", "turn")

    def test_wait_timeout_preserves_ids_without_interrupt(self):
        client = Mock()
        client.request.return_value = page([{"id": "turn", "status": "inProgress"}])
        with patch.object(app.mqtt_bus, "wait", side_effect=TimeoutError):
            with self.assertRaises(app.CommandError) as caught:
                app._wait_for_turn_completion(client, "thread", "turn")
        self.assertEqual(caught.exception.details, {"error": "wait_timeout",
            "threadId": "thread", "turnId": "turn", "interrupted": False})
        self.assertEqual([call.args[0] for call in client.request.call_args_list],
                         ["thread/turns/list"])

    def test_wait_any_bounds_only_default_reply(self):
        for full in (False, True):
            args = argparse.Namespace(pairs=[("thread", "turn")], timeout=2, full=full, json=True)
            output = io.StringIO()
            result = {"status": "completed", "reply": "x" * 1600}
            with patch.object(app.mqtt_bus, "wait_any", return_value=("thread", "turn"), create=True), patch.object(
                app, "_terminal_reply", return_value=result
            ), contextlib.redirect_stdout(output):
                app.cmd_wait_any(Mock(), args)
            self.assertEqual(len(json.loads(output.getvalue())["reply"]), 1600 if full else 1500)


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.args = argparse.Namespace(thread_id="thread", no_wait=False, prompt="private prompt",
                                       cwd=None, timeout=1, json=True)

    def test_unhealthy_bus_prevents_dispatch(self):
        client = Mock()
        with patch.object(app.mqtt_bus, "check", side_effect=RuntimeError, create=True):
            with self.assertRaisesRegex(app.CommandError, "bus_unhealthy"):
                app.cmd_send(client, self.args)
        client.request.assert_not_called()

    def test_journal_precedes_dispatch_and_records_id_before_register(self):
        client = Mock()
        self.args.no_wait = True
        with journal_scratch() as temp:
            def record():
                text = next(Path(temp).glob("*.json")).read_text()
                self.assertNotIn("private prompt", text)
                return json.loads(text)

            def start(method, params):
                self.assertEqual(method, "turn/start")
                self.assertEqual(record()["status"], "dispatching")
                return {"turn": {"id": "turn"}}

            def register(sock, thread, turn):
                self.assertEqual(record()["turnId"], "turn")
                raise OSError

            client.request.side_effect = start
            with patch.dict(os.environ, CODEX_DISPATCH_JOURNAL_DIR=temp), patch.object(
                app.mqtt_bus, "register", side_effect=register
            ):
                with self.assertRaises(app.CommandError) as caught:
                    app.cmd_send(client, self.args)
            self.assertEqual(caught.exception.details["turnId"], "turn")
            self.assertTrue(Path(caught.exception.details["journal"]).is_file())
            client.request.assert_called_once()

    def test_lost_start_response_preserves_uncertain_journal_without_retry(self):
        client = Mock()
        client.request.side_effect = TimeoutError
        self.args.no_wait = True
        with journal_scratch() as temp, patch.dict(
            os.environ, CODEX_DISPATCH_JOURNAL_DIR=temp
        ):
            with self.assertRaisesRegex(app.CommandError, "dispatch_uncertain") as caught:
                app.cmd_send(client, self.args)
            data = json.loads(Path(caught.exception.details["journal"]).read_text())
            self.assertEqual((data["status"], data["turnId"]), ("dispatching", None))
        client.request.assert_called_once()


class DispatchGuardTests(unittest.TestCase):
    T = "01a25a48-78a5-7932-89ac-4b516d2270ad"

    def args(self, prompt):
        return argparse.Namespace(thread_id=self.T, no_wait=True, prompt=prompt,
                                  cwd=None, timeout=1, json=True)

    def assert_rejected_before_dispatch(self, prompt, code):
        client = Mock()
        with journal_scratch() as temp, patch.dict(os.environ, CODEX_DISPATCH_JOURNAL_DIR=temp):
            with self.assertRaisesRegex(app.CommandError, code) as caught:
                app.cmd_send(client, self.args(prompt))
            self.assertEqual(list(Path(temp).iterdir()), [])
        self.assertFalse(caught.exception.details["dispatched"])
        client.request.assert_not_called()

    def test_bad_briefs_rejected_before_journal(self):
        with journal_scratch() as temp:
            empty = Path(temp) / "empty.md"
            empty.write_text(" \n")
            self.assert_rejected_before_dispatch("@" + str(empty), "empty_brief")
            self.assert_rejected_before_dispatch("@" + temp + "/briefs/.md", "invalid_brief_path")
            self.assert_rejected_before_dispatch("@relative/brief.md", "invalid_brief_path")
            self.assert_rejected_before_dispatch("@" + temp + "/missing.md", "brief_unreadable")
            self.assert_rejected_before_dispatch("   ", "empty_prompt")

    def test_thread_and_pair_ids_must_be_bare_uuids(self):
        self.assertEqual(app.thread_id_arg(self.T), self.T)
        for bad in (self.T + " A1-worker", "thread", ""):
            with self.assertRaises(argparse.ArgumentTypeError):
                app.thread_id_arg(bad)
        self.assertEqual(app.parse_pair(f"{self.T}/{self.T}"), (self.T, self.T))
        with self.assertRaises(argparse.ArgumentTypeError):
            app.parse_pair(f"{self.T}/turn")

    def test_compact_resumes_then_starts_compaction(self):
        client = Mock()
        client.request.return_value = {}
        with contextlib.redirect_stdout(io.StringIO()) as out:
            app.cmd_compact(client, argparse.Namespace(thread_id=self.T))
        methods = [c.args[0] for c in client.request.call_args_list]
        self.assertEqual(methods, ["thread/resume", "thread/compact/start"])
        self.assertTrue(json.loads(out.getvalue())["compactStarted"])


class DeadlineTests(unittest.TestCase):
    def test_fragment_trickle_cannot_restart_deadline(self):
        client = app.AppServerClient(timeout=0.12)
        client.sock, peer = socket.socketpair()
        # Send a single fragmented text message slowly enough to overrun the RPC deadline.
        def trickle():
            try:
                peer.recv(4096)
                for index in range(30):
                    peer.sendall(bytes([1 if index == 0 else 0, 1, 65]))
                    time.sleep(0.02)
            except OSError:
                pass

        worker = threading.Thread(target=trickle)
        worker.start()
        start = time.monotonic()
        try:
            with self.assertRaises(TimeoutError):
                client.request("test", {})
            self.assertLess(time.monotonic() - start, 0.45)
            self.assertIsNone(client.sock)
        finally:
            client.close()
            peer.close()
            worker.join(timeout=1)


if __name__ == "__main__":
    unittest.main()
