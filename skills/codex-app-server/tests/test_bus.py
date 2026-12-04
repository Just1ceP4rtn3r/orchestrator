"""Bus tests use only an isolated runtime and an ephemeral port."""
import fcntl
import json
import os
from pathlib import Path
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import mqtt_bus as bus


class BusTests(unittest.TestCase):
    def setUp(self):
        root = Path(os.environ.get(
            'CODEX_BUS_TEST_ROOT', '/tmp/agent-work/codex-app-server/test/cache'
        ))
        root.mkdir(parents=True, exist_ok=True)
        directory = tempfile.TemporaryDirectory(prefix='test-bus-', dir=root)
        self.addCleanup(directory.cleanup)
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            port = reserve.getsockname()[1]
        runtime = Path(directory.name).resolve()
        self.enterContext(patch.multiple(bus, ROOT=runtime, PORT=port))
        self.enterContext(patch.dict(os.environ, CODEX_BUS_DIR=str(runtime), CODEX_MQTT_PORT=str(port)))
        self.addCleanup(self.cleanup_services)

    def cleanup_services(self):
        bus.stop_owned()
        self.assertIsNone(bus.owned('bridge'))
        self.assertIsNone(bus.owned('broker'))
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(('0.0.0.0', bus.PORT))

    def retained(self, topic):
        output = subprocess.check_output(
            [*bus.mqtt_args('mosquitto_sub'), '-t', topic, '-C', '1', '-W', '3'],
            timeout=4, stderr=subprocess.DEVNULL,
        )
        return json.loads(output)

    def test_registration_and_fail_fast_wait(self):
        one = bus.register(bus.ROOT / 'app.sock', 'thread', 'turn')
        two = bus.register(str(bus.ROOT) + '/./app.sock', 'thread', 'turn')
        self.assertEqual(one, two)
        self.assertEqual(list(bus.cache('watches').iterdir()), [bus.cache('watches') / one.split('/')[-1]])
        with self.assertRaisesRegex(RuntimeError, 'run start'):
            bus.wait(bus.ROOT / 'app.sock', 'thread', 'turn', 10)

    def test_foreign_listener_is_not_adopted_or_stopped(self):
        with socket.socket() as foreign:
            foreign.bind(('0.0.0.0', bus.PORT))
            foreign.listen()
            with self.assertRaisesRegex(RuntimeError, 'occupied'):
                bus.ensure()
            bus.stop_owned()
            with socket.create_connection(('127.0.0.1', bus.PORT), timeout=1):
                pass

    def test_foreign_process_record_cannot_be_stopped(self):
        with subprocess.Popen(['sleep', '10']) as foreign:
            try:
                bus.cache('').mkdir()
                bus.atomic(bus.cache('bridge.json'), dict(
                    pid=foreign.pid, runtime=str(bus.ROOT), port=bus.PORT, token='a' * 32,
                    identity=bus.identity(foreign.pid),
                ))
                bus.stop_owned()
                self.assertIsNone(foreign.poll())
            finally:
                foreign.terminate()

    def test_broker_replay_and_waiter_lease(self):
        sock = bus.ROOT / 'app.sock'
        topic = bus.register(sock, 'thread', 'turn')
        bus.cache('terminal').mkdir()
        value = {'turnId': 'turn', 'status': 'failed'}
        bus.atomic(bus.cache('terminal') / topic.split('/')[-1], value)
        bus.ensure()
        broker, bridge = bus.service_records()
        bus.ensure()
        self.assertEqual(bus.service_records(), (broker, bridge))
        self.assertEqual(self.retained(topic), value)
        with bus.lease('waiters', fcntl.LOCK_SH):
            with self.assertRaisesRegex(RuntimeError, 'waiters'):
                bus.stop_owned()
        with bus.lease('lifecycle', fcntl.LOCK_EX):
            bus.stop_process('broker')
        bus.ensure()
        self.assertNotEqual(bus.owned('broker')['token'], broker['token'])
        self.assertEqual(bus.owned('bridge'), bridge)
        self.assertEqual(self.retained(topic), value)

    def test_wait_any_verifies_exact_turn_and_discards_forged_hint(self):
        bus.ensure()
        sock = bus.ROOT / 'app.sock'
        forged = bus.register(sock, 'thread', 'forged')
        real = bus.register(sock, 'other', 'actual')
        bus.publish(forged, {'status': 'completed'}, retain=True)
        bus.publish(real, {'status': 'completed'}, retain=True)
        calls = []

        class Client:
            def connect(self):
                pass

            def close(self):
                pass

            def request(self, _method, params, timeout):
                calls.append(params.copy())
                if params['threadId'] == 'thread':
                    return {'data': [{'id': 'forged', 'status': 'inProgress'}]}
                if 'cursor' not in params:
                    return {'data': [{'id': 'unrelated', 'status': 'completed'}], 'nextCursor': 'page2'}
                return {'data': [{'id': 'actual', 'status': 'failed'}]}

        with patch.object(bus, 'app_client', return_value=Client()):
            self.assertEqual(bus.wait_any(sock, [('thread', 'forged'), ('other', 'actual')], 3),
                             ('other', 'actual'))
            self.assertTrue(any(call.get('cursor') == 'page2' for call in calls))
            with self.assertRaises(TimeoutError):
                bus.wait(sock, 'thread', 'forged', .3)
            self.assertEqual(sum(call['threadId'] == 'thread' for call in calls),
                             2 if calls[0]['threadId'] == 'thread' else 1)

    def test_bridge_retries_rpc_error_then_caches_only_metadata(self):
        from codex_app_server import AppServerClient

        sock = bus.ROOT / 'app.sock'
        turn_reads = []
        return_terminal = threading.Event()

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                while self.rfile.readline() not in (b'\r\n', b''):
                    pass
                self.request.sendall(b'HTTP/1.1 101 Switching Protocols\r\n\r\n')
                peer = AppServerClient()
                peer.sock = self.request
                while True:
                    try:
                        message = json.loads(peer._ws_recv_text(time.monotonic() + 5))
                    except (EOFError, OSError):
                        return
                    if 'id' not in message:
                        continue
                    response = {'jsonrpc': '2.0', 'id': message['id'], 'result': {}}
                    if message['method'] == 'thread/turns/list':
                        turn_reads.append(message['params']['threadId'])
                        if not return_terminal.is_set():
                            response.pop('result')
                            response['error'] = {'code': -32000, 'message': 'fixture-private-error'}
                        else:
                            response['result'] = {'data': [{
                                'id': 'done', 'status': 'completed',
                                'items': [{'text': 'fixture-private-reply'}],
                            }]}
                    payload = json.dumps(response).encode()
                    self.request.sendall(b'\x81\x7e' + struct.pack('!H', len(payload)) + payload)

        with socketserver.ThreadingUnixStreamServer(str(sock), Handler) as server:
            server.daemon_threads = True
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                topic = bus.register(sock, 'thread', 'done')
                bus.ensure()
                with patch('codex_app_server.DEFAULT_SOCKET', str(sock)):
                    bus.check()
                deadline = time.monotonic() + 3
                while not turn_reads and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(turn_reads)
                metadata = bus.cache('terminal') / topic.split('/')[-1]
                self.assertFalse(metadata.exists())
                return_terminal.set()
                expected = {'turnId': 'done', 'status': 'completed'}
                self.assertEqual(self.retained(topic), expected)
                self.assertEqual(json.loads(metadata.read_text()), expected)
                scans = len(turn_reads)
                time.sleep(1.2)
                self.assertEqual(len(turn_reads), scans)
                self.assertNotIn('fixture-private-error', (bus.ROOT / 'logs/bridge.log').read_text())
            finally:
                bus.stop_owned()
                server.shutdown()
                worker.join(timeout=2)

    def test_sigterm_releases_waiter_and_subscriber(self):
        bus.ensure()
        code = 'import mqtt_bus; mqtt_bus.wait("app.sock", "thread", "turn", 30)'
        env = {**os.environ, 'PYTHONPATH': str(bus.SCRIPT.parent)}
        with subprocess.Popen([sys.executable, '-B', '-c', code], env=env) as waiter:
            def children():
                output = subprocess.run(['pgrep', '-P', str(waiter.pid), '-x', 'mosquitto_sub'],
                                        capture_output=True, text=True).stdout
                return [int(pid) for pid in output.split()]

            try:
                deadline = time.monotonic() + 3
                pids = children()
                while not pids and time.monotonic() < deadline:
                    time.sleep(.03)
                    pids = children()
                self.assertEqual(len(pids), 1)
                with self.assertRaisesRegex(RuntimeError, 'waiters'):
                    bus.stop_owned()
                waiter.terminate()
                self.assertEqual(waiter.wait(timeout=3), 143)
                self.assertIsNone(bus.identity(pids[0]))
                bus.stop_owned()
            finally:
                if waiter.poll() is None:
                    waiter.terminate()
                    waiter.wait(timeout=3)

    def test_check_distinguishes_unreachable_app_server(self):
        bus.ensure()
        with patch('codex_app_server.DEFAULT_SOCKET', str(bus.ROOT / 'missing')):
            with self.assertRaisesRegex(RuntimeError, 'app-server connectivity'):
                bus.check()


if __name__ == '__main__':
    unittest.main()
