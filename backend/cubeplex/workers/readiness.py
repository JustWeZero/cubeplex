"""Readiness of this container only. Never used to establish lease ownership."""

import socket
import sys
import time
from pathlib import Path
from tempfile import gettempdir

from redis import Redis

from cubeplex.workers.celery_app import app, broker

HEARTBEAT = Path(gettempdir()) / "cubeplex-dispatcher.ready"


def ready(role: str) -> bool:
    if role == "dispatcher":
        if not HEARTBEAT.exists() or time.time() - HEARTBEAT.stat().st_mtime > 30:
            return False
        with Redis.from_url(broker, socket_connect_timeout=2, socket_timeout=2) as client:
            return bool(client.ping())
    if role == "worker":
        node = f"celery@{socket.gethostname()}"
        return {node: {"ok": "pong"}} in app.control.ping(destination=[node], timeout=3)
    return False


if __name__ == "__main__":
    sys.exit(0 if ready(sys.argv[1]) else 1)
