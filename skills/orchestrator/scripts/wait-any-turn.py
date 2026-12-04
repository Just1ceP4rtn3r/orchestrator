#!/usr/bin/env python3
"""Compatibility entry point for the MQTT-backed wait-any command."""
import os
from pathlib import Path
import sys


if __name__ == '__main__':
    client = Path(__file__).resolve().parents[2] / 'codex-app-server/scripts/codex_app_server.py'
    os.execv(sys.executable, [sys.executable, '-B', str(client), 'wait-any',
                            '--timeout', '900', '--json', *sys.argv[1:]])
