"""Explicit Mosquitto completion bus. Only terminal metadata is persisted."""
from collections import OrderedDict, deque
from contextlib import contextmanager
import fcntl
import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid

ROOT = Path(os.environ.get('CODEX_BUS_DIR', '/tmp/agent-work/codex-app-server/mqtt-service')).expanduser().resolve()
PORT = int(os.environ.get('CODEX_MQTT_PORT', '18883'))
SCRIPT = Path(__file__).resolve()
PREFIX = 'codex/completed/'
TERMINAL = {'completed', 'failed', 'interrupted'}
_CHILDREN = {}
FAULTS = (OSError, EOFError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError, TypeError)


def cache(name):
    return ROOT / 'cache' / name


def atomic(path, value):
    tmp = path.with_name(f'.{path.name}.{uuid.uuid4().hex}')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w') as file:
            json.dump(value, file)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def lease(name, operation):
    cache('').mkdir(parents=True, exist_ok=True)
    with cache(name + '.lock').open('a') as file:
        fcntl.flock(file, operation)
        yield


def binary(name):
    path = shutil.which(name)
    if not path and name == 'mosquitto' and Path('/opt/homebrew/sbin/mosquitto').is_file():
        path = '/opt/homebrew/sbin/mosquitto'
    if not path:
        raise RuntimeError(f'Missing {name}')
    return path


def mqtt_args(tool):
    return [binary(tool), '-h', '127.0.0.1', '-p', str(PORT), '-q', '1']


def publish(topic, value, retain=False):
    args = ['-r'] if retain else []
    subprocess.run([*mqtt_args('mosquitto_pub'), *args, '-t', topic, '-m', json.dumps(value)],
                   stdin=subprocess.DEVNULL, capture_output=True, timeout=2, check=True)


def identity(pid):
    result = subprocess.run(['ps', '-ww', '-p', str(pid), '-o', 'stat=', '-o', 'lstart=', '-o', 'command='],
                            capture_output=True, text=True, timeout=2)
    fields = result.stdout.strip().split(maxsplit=6)
    if len(fields) != 7 or fields[0].startswith('Z'):
        return None
    return fields[1:]


def owned(name):
    try:
        record = json.loads(cache(name + '.json').read_text())
        pid, token = record['pid'], record['token']
        if not isinstance(pid, int) or pid < 2 or uuid.UUID(hex=token).hex != token:
            return None
        marker = (f'{SCRIPT} bridge {ROOT} {PORT} {token}' if name == 'bridge'
                  else f'-c {cache("broker-" + token + ".conf")}')
        current = identity(pid)
        if (record['runtime'] == str(ROOT) and record['port'] == PORT and current
                and current[:-1] == record['identity'][:-1] and current[-1].endswith(' ' + marker)):
            return record
    except (FileNotFoundError, KeyError, ValueError, TypeError):
        pass
    return None


def spawn(name, command, token):
    with (ROOT / 'logs' / f'{name}.log').open('a') as log:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   start_new_session=True)
    try:
        snapshot = identity(process.pid)
        if not snapshot:
            raise RuntimeError(f'{name} exited during startup')
        record = dict(pid=process.pid, token=token, identity=snapshot, runtime=str(ROOT), port=PORT)
        atomic(cache(name + '.json'), record)
        with (ROOT / 'logs/services.txt').open('a') as log:
            log.write(json.dumps(dict(name=name, command=command, **record)) + '\n')
    except BaseException:
        process.terminate()
        process.wait(timeout=5)
        cache(name + '.json').unlink(missing_ok=True)
        raise
    _CHILDREN[token] = process


def stop_process(name):
    record = owned(name)
    if not record:
        return
    pid = record['pid']
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 5
    while owned(name) == record:
        if time.monotonic() >= deadline:
            raise RuntimeError(f'{name} did not stop (PID {pid})')
        time.sleep(.05)
    child = _CHILDREN.pop(record['token'], None)
    if child:
        child.wait(timeout=1)
    cache(name + '.json').unlink(missing_ok=True)
    if name == 'broker':
        cache('broker-' + record['token'] + '.conf').unlink(missing_ok=True)


def broker_probe(record):
    # A successful publish alone could be answered by another runtime.
    result = subprocess.run([binary('lsof'), '-nP', '-a', '-p', str(record['pid']),
                             f'-iTCP:{PORT}', '-sTCP:LISTEN', '-Fp'],
                            capture_output=True, text=True, timeout=2)
    if f'p{record["pid"]}' not in result.stdout.splitlines():
        raise RuntimeError('Owned broker is not listening')
    publish('codex/health/' + record['token'], 'ok')


def service_records():
    broker, bridge_record = owned('broker'), owned('bridge')
    if not broker or not bridge_record:
        raise RuntimeError('Completion bus unavailable for this runtime; run start')
    return broker, bridge_record


def app_client(sock, timeout=2):
    from codex_app_server import AppServerClient

    return AppServerClient(sock_path=sock, timeout=timeout, client_name='codex-mqtt-bus')


def check():
    from codex_app_server import DEFAULT_SOCKET

    broker, _ = service_records()
    try:
        broker_probe(broker)
    except FAULTS:
        raise RuntimeError('Owned broker failed its MQTT health check') from None
    client = app_client(canonical_socket(DEFAULT_SOCKET))
    try:
        client.connect()
    except FAULTS:
        raise RuntimeError('Codex app-server connectivity check failed') from None
    finally:
        client.close()


def ensure():
    with lease('lifecycle', fcntl.LOCK_EX):
        for directory in ('logs', 'cache/watches', 'cache/terminal'):
            (ROOT / directory).mkdir(parents=True, exist_ok=True)
        for name in ('bridge', 'broker'):
            refuse_legacy(name)
        created = []
        config = None
        try:
            broker = owned('broker')
            if not broker:
                # Fail even if the foreign listener speaks MQTT.
                with socket.socket() as probe:
                    try:
                        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                        probe.bind(('0.0.0.0', PORT))
                    except OSError:
                        raise RuntimeError(f'Broker port {PORT} is already occupied') from None
                token = uuid.uuid4().hex
                config = cache(f'broker-{token}.conf')
                config.write_text(f'listener {PORT} 0.0.0.0\nallow_anonymous true\npersistence false\n')
                spawn('broker', [binary('mosquitto'), '-c', str(config)], token)
                created.append('broker')
                broker = owned('broker')
                if not broker:
                    raise RuntimeError('Broker exited during startup')
            deadline = time.monotonic() + 5
            while True:
                try:
                    broker_probe(broker)
                    break
                except FAULTS:
                    if time.monotonic() >= deadline or owned('broker') != broker:
                        raise RuntimeError('Owned broker unavailable; inspect broker.log') from None
                    time.sleep(.1)
            if not owned('bridge'):
                token = uuid.uuid4().hex
                spawn('bridge', [sys.executable, '-B', str(SCRIPT), 'bridge', str(ROOT), str(PORT), token], token)
                created.append('bridge')
            service_records()
        except BaseException:
            for name in reversed(created):
                stop_process(name)
            if config and not owned('broker'):
                config.unlink(missing_ok=True)
            raise


def refuse_legacy(name):
    path = cache(name + '.pid')
    if path.exists() and identity(int(path.read_text())):
        raise RuntimeError(f'Legacy {name} record is live; stop it with its original owner')


def stop_owned():
    with lease('lifecycle', fcntl.LOCK_EX):
        try:
            with lease('waiters', fcntl.LOCK_EX | fcntl.LOCK_NB):
                for name in ('bridge', 'broker'):
                    refuse_legacy(name)
                stop_process('bridge')
                stop_process('broker')
        except BlockingIOError:
            raise RuntimeError('Cannot stop completion bus while waiters hold a lease') from None


def canonical_socket(sock):
    return str(Path(sock).expanduser().resolve())


def watch_key(sock, thread, turn):
    return hashlib.sha256(json.dumps([sock, thread, turn]).encode()).hexdigest()


def register(sock, thread, turn):
    if not all(isinstance(value, str) and value for value in (thread, turn)):
        raise ValueError('Missing threadId or turnId')
    sock = canonical_socket(sock)
    key = watch_key(sock, thread, turn)
    directory = cache('watches')
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / key
    if not target.exists():
        atomic(target, [sock, thread, turn])
    return PREFIX + key


def terminal(client, thread, turn, deadline):
    cursor = None
    seen = set()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Turn lookup exceeded its deadline')
        params = {'threadId': thread, 'limit': 100}
        if cursor:
            params['cursor'] = cursor
        page = client.request('thread/turns/list', params, timeout=remaining)
        for entry in page['data']:
            if entry['id'] == turn:
                status = entry['status']
                return status if status in TERMINAL else None
        cursor = page.get('nextCursor')
        if not cursor:
            return None
        if cursor in seen:
            raise RuntimeError('Repeated turn-list cursor')
        seen.add(cursor)


@contextmanager
def wait_signal():
    # SIGINT already unwinds Python; make ordinary service termination do so too.
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def terminate(_signum, _frame):
        raise SystemExit(143)

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def collect(sock, topics, timeout):
    deadline = time.monotonic() + timeout
    args = mqtt_args('mosquitto_sub') + ['-F', '%t']
    for topic in topics:
        args.extend(('-t', topic))
    with wait_signal(), subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL) as sub, selectors.DefaultSelector() as selector:
        selector.register(sub.stdout, selectors.EVENT_READ)
        pending = {}
        buffer = b''
        try:
            while (now := time.monotonic()) < deadline:
                for topic, (due, delay) in list(pending.items()):
                    if due > now:
                        continue
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    client = app_client(sock, min(remaining, 2))
                    thread, turn = topics[topic]
                    try:
                        client.connect()
                        if terminal(client, thread, turn, min(deadline, time.monotonic() + 2)):
                            return thread, turn
                    except FAULTS:
                        # A valid signal can arrive during an app-server outage.
                        pending[topic] = (time.monotonic() + delay, min(delay * 2, 5))
                    else:
                        # An untrusted hint about a nonterminal turn is discarded.
                        pending.pop(topic, None)
                    finally:
                        client.close()
                wake = min([deadline, *(entry[0] for entry in pending.values())])
                if not selector.select(max(0, wake - time.monotonic())):
                    continue
                chunk = os.read(sub.stdout.fileno(), 65536)
                if not chunk:
                    raise RuntimeError('MQTT subscription ended; check the completion bus')
                lines = (buffer + chunk).split(b'\n')
                buffer = lines.pop()
                for line in lines:
                    topic = line.decode('ascii', errors='replace')
                    if topic in topics:
                        pending.setdefault(topic, (0, .25))
        finally:
            if sub.poll() is None:
                sub.terminate()
                try:
                    sub.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    sub.kill()
                    sub.wait()
    raise TimeoutError('Timed out waiting for completion; tasks were not interrupted')


def wait_any(sock, pairs, timeout):
    if timeout <= 0:
        raise ValueError('timeout must be positive')
    pairs = list(pairs)
    if not pairs:
        raise ValueError('No turns to wait for')
    sock = canonical_socket(sock)
    try:
        with lease('waiters', fcntl.LOCK_SH | fcntl.LOCK_NB):
            service_records()
            topics = {register(sock, thread, turn): (thread, turn) for thread, turn in pairs}
            return collect(sock, topics, timeout)
    except BlockingIOError:
        raise RuntimeError('Completion bus is stopping') from None


def wait(sock, thread, turn, timeout):
    return wait_any(sock, [(thread, turn)], timeout)


def watch_files(directory):
    return (p for p in directory.iterdir() if len(p.name) == 64 and all(c in '0123456789abcdef' for c in p.name))


def bridge(root, port, token):
    if (root, port) != (str(ROOT), str(PORT)):
        raise RuntimeError('Bridge runtime mismatch')
    clients = OrderedDict()
    completed = {}
    unpublished = {}
    pending = deque()
    watches = {}
    retry = {}
    socket_retry = {}
    broker_record = None
    last_log = {}
    next_refresh = 0
    watch_stamp = None

    def log_fault(scope, exc):
        label = (scope, type(exc).__name__)
        now = time.monotonic()
        if now - last_log.get(label, float('-inf')) >= 30:
            print(f'{scope}: {label[1]} (retrying)', flush=True)
            last_log[label] = now

    def defer(schedule, key):
        delay = min(schedule.get(key, (0, .25))[1] * 2, 8)
        schedule[key] = (time.monotonic() + delay, delay)

    def forget(sock):
        client = clients.pop(sock, None)
        if client:
            client.close()

    for _ in range(40):
        record = owned('bridge')
        if record and record['pid'] == os.getpid() and record['token'] == token:
            break
        time.sleep(.05)
    else:
        raise RuntimeError('Bridge has no matching ownership record')

    while True:
        now = time.monotonic()
        if now >= next_refresh:
            next_refresh = now + 1
            current = owned('broker')
            if current != broker_record:
                broker_record = current
                unpublished = completed.copy()
            directory = cache('watches')
            stamp = directory.stat().st_mtime_ns
            changed = stamp != watch_stamp
            watch_stamp = stamp
            for path in watch_files(directory) if changed else ():
                if path.name in watches:
                    continue
                try:
                    sock, thread, turn = json.loads(path.read_text())
                    # Accept existing hashed records while canonicalizing new registrations.
                    if path.name != watch_key(sock, thread, turn):
                        continue
                    result = cache('terminal') / path.name
                    if result.exists():
                        value = json.loads(result.read_text())
                        if value['turnId'] == turn and value['status'] in TERMINAL:
                            completed[path.name] = unpublished[path.name] = {
                                'turnId': turn, 'status': value['status']
                            }
                    watches[path.name] = (canonical_socket(sock), thread, turn)
                    if path.name not in completed:
                        pending.append(path.name)
                except FAULTS as exc:
                    log_fault('watch', exc)
                    watch_stamp = None
        ready = (key for key in unpublished if retry.get(key, (0, 0))[0] <= now)
        for key in list(islice(ready, 16)) if broker_record else ():
            try:
                publish(PREFIX + key, completed[key], retain=True)
                unpublished.pop(key)
                retry.pop(key, None)
            except FAULTS as exc:
                log_fault('publish', exc)
                defer(retry, key)
                break
        for _ in range(min(len(pending), 16)):
            key = pending.popleft()
            sock, thread, turn = watches[key]
            if max(retry.get(key, (0, 0))[0], socket_retry.get(sock, (0, 0))[0]) <= time.monotonic():
                try:
                    if sock not in clients:
                        if len(clients) >= 8:
                            forget(next(iter(clients)))
                        clients[sock] = app_client(sock)
                        try:
                            clients[sock].connect()
                        except FAULTS:
                            defer(socket_retry, sock)
                            raise
                        socket_retry.pop(sock, None)
                    client = clients[sock]
                    clients.move_to_end(sock)
                    status = terminal(client, thread, turn, time.monotonic() + 2)
                    client.notifications.clear()
                    if status:
                        value = {'turnId': turn, 'status': status}
                        atomic(cache('terminal') / key, value)
                        completed[key] = unpublished[key] = value
                        retry.pop(key, None)
                    else:
                        retry[key] = (time.monotonic() + 1, .25)
                except FAULTS as exc:
                    forget(sock)
                    log_fault('app-server or terminal cache', exc)
                    defer(retry, key)
            if key not in completed:
                pending.append(key)
            if time.monotonic() >= next_refresh:
                break
        time.sleep(.1 if pending or (broker_record and unpublished) else .5)


def main():
    action = sys.argv[1] if len(sys.argv) > 1 else 'check'
    try:
        if action == 'bridge' and len(sys.argv) == 5:
            bridge(*sys.argv[2:])
        elif action == 'start':
            ensure()
            print(f'Broker listening on 0.0.0.0:{PORT}; bridge started')
        elif action == 'check':
            check()
            print('Broker, bridge and app-server ready')
        elif action == 'stop':
            stop_owned()
            print('Owned services stopped')
        else:
            raise RuntimeError('Usage: mqtt_bus.py start|check|stop')
    except FAULTS as exc:
        message = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        raise SystemExit(message) from None


if __name__ == '__main__':
    main()
