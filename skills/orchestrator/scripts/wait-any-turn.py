#!/usr/bin/env python3
"""Wait for one dispatched Codex turn on the local managed app-server."""
import argparse
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'codex-app-server' / 'scripts'))
from codex_app_server import AppServerClient


def wait_any(client, targets, deadline):
    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError('worker wait expired')
        return seconds

    def result(thread, turn):
        if (thread, turn.get('id')) in targets and turn.get('status') in {
                'completed', 'failed', 'interrupted'}:
            return dict(threadId=thread, turnId=turn['id'], status=turn['status'])

    for thread in dict.fromkeys(thread for thread, _ in targets):
        client.request('thread/resume', {'threadId': thread, 'excludeTurns': True}, remaining())
        # Subscribe first so a completion racing this snapshot remains queued.
        params = {'threadId': thread, 'limit': 10}
        wanted = {turn for owner, turn in targets if owner == thread}
        while wanted:
            try:
                page = client.request('thread/turns/list', params, remaining())
            except RuntimeError as exc:
                if '"code": -32601' not in str(exc):
                    raise
                snapshot = client.request('thread/read', {'threadId': thread, 'includeTurns': True}, remaining())
                page = {'data': snapshot['thread']['turns']}
            for turn in page['data']:
                hit = result(thread, turn)
                if hit:
                    return hit
                wanted.discard(turn['id'])
            if wanted and not page.get('nextCursor'):
                raise ValueError(f'Unknown dispatched turn in {thread}: {sorted(wanted)}')
            params['cursor'] = page.get('nextCursor')

    def events():
        yield from client.notifications
        client.notifications.clear()
        while True:
            yield client.recv_json(timeout=remaining())

    for msg in events():
        if msg.get('method') == 'turn/completed':
            params = msg['params']
            hit = result(params['threadId'], params['turn'])
            if hit:
                return hit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('targets', nargs='+', metavar='THREAD_ID/TURN_ID')
    parser.add_argument('--timeout', type=int, default=900)
    args = parser.parse_args()
    targets = [s.split('/') for s in args.targets]
    if any(len(t) != 2 or not all(t) for t in targets) or args.timeout <= 0:
        parser.error('expected thread/turn pairs and a positive timeout')
    client = AppServerClient(timeout=min(args.timeout, 30))
    try:
        deadline = time.monotonic() + args.timeout
        client.connect()
        print(json.dumps(wait_any(client, [tuple(t) for t in targets], deadline)))
    except (OSError, RuntimeError, ValueError) as exc:
        print(json.dumps(dict(status='watchError', error=str(exc))))
        return 1
    finally:
        client.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
