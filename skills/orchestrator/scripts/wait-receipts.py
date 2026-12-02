#!/usr/bin/env python3
"""Block until worker receipts are present, fresh, and parseable."""
import argparse
from contextlib import ExitStack
import ctypes
import errno
import json
import math
import os
from pathlib import Path
import select
import stat
import sys
import time


def invalid_constant(value):
    raise ValueError(value)


def ready(path, threshold, force_json):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not info.st_size:
                return False
            if threshold is not None and info.st_mtime_ns <= threshold:
                return False
            if force_json or path.suffix.lower() == '.json':
                json.load(stream, parse_constant=invalid_constant)
            current = path.stat()
            return (os.path.samestat(current, info)
                    and current.st_size == info.st_size
                    and current.st_ctime_ns == info.st_ctime_ns)
    except (FileNotFoundError, IsADirectoryError, ValueError, RecursionError):
        return False


def kqueue_watch(stack, dirs):
    queue = select.kqueue()
    stack.callback(queue.close)

    def register(fd):
        event = select.kevent(fd, filter=select.KQ_FILTER_VNODE,
                              flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                              fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_ATTRIB |
                                     select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME)
        queue.control([event], 0, 0)

    for directory in dirs:
        fd = os.open(directory, os.O_EVTONLY)
        stack.callback(os.close, fd)
        register(fd)

    # Directory events cover creation/replacement. File events cover in-place
    # completion of partial JSON. Arm both before checking the snapshot.
    def arm(files, paths):
        for path in paths:
            try:
                fd = os.open(path, os.O_EVTONLY)
            except FileNotFoundError:
                continue
            files.callback(os.close, fd)
            register(fd)

    return arm, lambda timeout: queue.control(None, 1, timeout)


def inotify_watch(stack, dirs):
    libc = ctypes.CDLL(None, use_errno=True)
    init = libc.inotify_init1
    add = libc.inotify_add_watch
    init.argtypes = [ctypes.c_int]
    add.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]

    def checked(result):
        if result == -1:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
        return result

    fd = checked(init(os.O_CLOEXEC | os.O_NONBLOCK))
    stack.callback(os.close, fd)
    # MODIFY, ATTRIB, CLOSE_WRITE, MOVED_TO, CREATE
    for directory in dirs:
        checked(add(fd, os.fsencode(directory), 0x002 | 0x004 | 0x008 | 0x080 | 0x100))

    def wait(timeout):
        if select.select([fd], [], [], timeout)[0]:
            os.read(fd, 65536)

    return wait


def main():
    started = time.monotonic()
    started_ns = time.time_ns()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('paths', nargs='+')
    parser.add_argument('--any', action='store_true', help='Return on first valid receipt')
    parser.add_argument('--json', action='store_true', help='Validate JSON for all suffixes')
    parser.add_argument('--timeout', type=float, help='Maximum seconds to wait')
    fresh = parser.add_mutually_exclusive_group()
    fresh.add_argument('--fresh', action='store_true', help='Require mtime after startup')
    fresh.add_argument('--newer-than', type=float, metavar='UNIX_SECONDS')
    args = parser.parse_args()
    if args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout < 0):
        parser.error('timeout must be finite and nonnegative')
    threshold = started_ns if args.fresh else None
    if args.newer_than is not None:
        if not math.isfinite(args.newer_than):
            parser.error('newer-than must be finite')
        threshold = int(args.newer_than * 1_000_000_000)
    paths = list(dict.fromkeys(Path(p).expanduser().absolute() for p in args.paths))
    dirs = {p.parent for p in paths}
    with ExitStack() as stack:
        for directory in dirs:
            directory.mkdir(parents=True, exist_ok=True)
        arm = None
        backend = 'fallback'
        if hasattr(select, 'kqueue'):
            arm, wait = kqueue_watch(stack, dirs)
            backend = 'kqueue'
        elif sys.platform.startswith('linux'):
            try:
                wait = inotify_watch(stack, dirs)
                backend = 'inotify'
            except AttributeError:
                pass
            except OSError as exc:
                if exc.errno != errno.ENOSYS:
                    raise
        while True:
            with ExitStack() as files:
                if arm:
                    arm(files, paths)
                present = [str(p) for p in paths if ready(p, threshold, args.json)]
                elapsed = time.monotonic() - started
                summary = dict(backend=backend, elapsedSec=round(elapsed, 3))
                if len(present) == len(paths) or (args.any and present):
                    summary.update(status='ready', arrived=present)
                    break
                remaining = None if args.timeout is None else args.timeout - elapsed
                if remaining is not None and remaining <= 0:
                    summary.update(status='timeout', present=present,
                                   missing=[str(p) for p in paths if str(p) not in present])
                    break
                if backend == 'fallback':
                    time.sleep(1 if remaining is None else min(1, remaining))
                else:
                    wait(remaining)
    print(json.dumps(summary, separators=(',', ':')))
    return int(summary['status'] == 'timeout')


if __name__ == '__main__':
    sys.exit(main())
