"""Keep a private local socket connected to a remote Codex daemon via OpenSSH."""
import argparse
import signal
import subprocess
import tempfile
import time
from datetime import date
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-p", "--port", type=int, help="SSH port (default from SSH config)")
    parser.add_argument("host", help="SSH alias or user@host")
    parser.add_argument("socket", help="Absolute remote app-server socket path")
    args = parser.parse_args()
    if not args.socket.startswith("/") or ":" in args.socket:
        parser.error("use an absolute remote socket path without colons")

    root = Path("/tmp/agent-work/orchestrator") / date.today().strftime("%Y%m%d-ssh") / "cache"
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as directory:
        local = Path(directory) / "codex.sock"
        cmd = ["ssh", "-NT", "-S", "none", "-o", "ExitOnForwardFailure=yes",
               "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30"]
        if args.port is not None:
            cmd.extend(["-p", str(args.port)])
        cmd.extend(["-L", f"{local}:{args.socket}", "--", args.host])
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        with subprocess.Popen(cmd) as ssh:
            try:
                while not local.exists():
                    if ssh.poll() is not None:
                        return ssh.returncode or 1
                    time.sleep(0.1)
                print(local, flush=True)
                return ssh.wait()
            except KeyboardInterrupt:
                return 130
            finally:
                if ssh.poll() is None:
                    ssh.terminate()


if __name__ == "__main__":
    raise SystemExit(main())
