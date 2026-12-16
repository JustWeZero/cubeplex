"""Bound the lifetime of the real workers used by opt-in protocol tests."""

import os
import signal
import subprocess
import sys
from contextlib import suppress


def start_worker(
    queue: str,
    *,
    env: dict[str, str],
    node: str | None = None,
    solo: bool = False,
    quiet: bool = False,
) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "celery",
            "-A",
            "cubeplex.workers.celery_app:app",
            "worker",
            "-P",
            "solo" if solo or os.name == "nt" else "prefork",
            "-c",
            "1",
            "-Q",
            queue,
            "-n",
            node or f"{queue}@%h",
            "--without-gossip",
            "--without-mingle",
        ],
        env=env,
        stdout=subprocess.DEVNULL if quiet else None,
        stderr=subprocess.DEVNULL if quiet else None,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        start_new_session=os.name != "nt",
    )


def stop_worker(worker: subprocess.Popen[bytes]) -> None:
    if worker.poll() is None:
        worker.terminate()
    try:
        worker.wait(timeout=10)
    except subprocess.TimeoutExpired:
        if sys.platform == "win32":
            worker.kill()
        else:
            # Prefork pool children can outlive the parent on a forced shutdown.
            with suppress(ProcessLookupError):
                os.killpg(worker.pid, signal.SIGKILL)
        worker.wait(timeout=5)
