"""Docker healthcheck: the heartbeat file must exist and be fresh.

Usage (inside the container):
    python -m worker.healthcheck

The poll loop and the processing heartbeat refresh the file at least every
``SQS_WAIT_TIME_SECONDS`` / ``SQS_VISIBILITY_HEARTBEAT_SECONDS``, so a stale
file means the worker stopped making progress.
"""

from __future__ import annotations

import os
import sys
import time

from worker.config import DEFAULT_HEARTBEAT_PATH


def is_healthy(path: str, max_age_seconds: float, *, now: float | None = None) -> bool:
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return False
    current = time.time() if now is None else now
    return (current - mtime) <= max_age_seconds


def main() -> int:
    path = os.environ.get("WORKER_HEARTBEAT_PATH") or DEFAULT_HEARTBEAT_PATH
    raw_max_age = os.environ.get("WORKER_HEARTBEAT_MAX_AGE_SECONDS") or "90"
    try:
        max_age = float(raw_max_age)
    except ValueError:
        max_age = 90.0
    return 0 if is_healthy(path, max_age) else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
