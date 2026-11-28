"""Run the paper bot and the dashboard in one container.

Used by the Dockerfile default command so a single Coolify "Application"
(Dockerfile build pack) runs both processes. The docker-compose deployment
overrides this and runs each service separately.

If either process exits, the supervisor stops the other and exits non-zero so
the container restart policy can bring the stack back.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(ROOT, "config.paper.json")
BOT_CMD = [sys.executable, "-m", "cli", "run", "--config", CONFIG]
WEB_CMD = [sys.executable, "-m", "web"]

_stopping = False


def _handle_signal(_signum: int, _frame: object) -> None:
    global _stopping
    _stopping = True


def _stop(procs: list[tuple[str, subprocess.Popen]]) -> None:
    for name, proc in procs:
        if proc.poll() is None:
            print(f"[supervisor] stopping {name}", flush=True)
            proc.terminate()
    deadline = time.time() + 10
    for name, proc in procs:
        timeout = max(0.1, deadline - time.time())
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            print(f"[supervisor] killing {name}", flush=True)
            proc.kill()


def main() -> None:
    global _stopping
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    procs = [
        ("bot", subprocess.Popen(BOT_CMD, cwd=ROOT)),
        ("web", subprocess.Popen(WEB_CMD, cwd=ROOT)),
    ]
    print(
        f"[supervisor] started bot pid={procs[0][1].pid} web pid={procs[1][1].pid}",
        flush=True,
    )

    exit_code = 0
    while not _stopping:
        for name, proc in procs:
            code = proc.poll()
            if code is not None:
                print(f"[supervisor] {name} exited with code {code}; shutting down",
                      flush=True)
                exit_code = code or 1
                _stopping = True
                break
        time.sleep(1)

    _stop(procs)
    print("[supervisor] stopped", flush=True)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
