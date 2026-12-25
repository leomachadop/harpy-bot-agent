"""Cross-process concurrency lock for the single Android emulator screen."""

from __future__ import annotations

import errno
import fcntl
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


class EmulatorBusyError(RuntimeError):
    """Raised when the emulator lock cannot be acquired before the timeout."""


def state_dir() -> Path:
    """Return the persistent mobile state directory."""
    return Path(os.environ.get("HARPY_MOBILE_STATE_DIR", "/opt/data/mobile-checkpoints"))


def lock_path() -> Path:
    """Return the lock file path inside the state directory."""
    return state_dir() / ".lock"


@contextmanager
def emulator_lock(
    timeout_seconds: float = 60.0,
    poll_interval: float = 0.25,
    path: Path | None = None,
) -> Iterator[Path]:
    """Acquire an exclusive ``fcntl.flock`` on the emulator lock file.

    The lock is released automatically when the process exits, so a crashed
    run never leaves a stale lock behind. Raises ``EmulatorBusyError`` when
    another holder keeps the lock longer than ``timeout_seconds``.
    """
    if timeout_seconds < 0:
        raise ValueError("timeout_seconds must be >= 0")
    target = path or lock_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target, os.O_RDWR | os.O_CREAT, 0o644)
    deadline = time.monotonic() + timeout_seconds
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if time.monotonic() >= deadline:
                    raise EmulatorBusyError(
                        f"emulator is busy: lock not acquired within {timeout_seconds:g}s"
                    ) from None
                time.sleep(poll_interval)
        os.ftruncate(fd, 0)
        os.write(fd, f"pid={os.getpid()} acquired_at={time.time():.0f}\n".encode())
        yield target
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
