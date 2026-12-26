"""ADB access to the Android emulator plus media export for Telegram delivery.

The worker container mounts the Hermes data volume (``/opt/data``) read-only,
but that directory is mode 0700 and owned by the ``hermes`` user, so the
worker (uid 10001) cannot read files inside it. ``/workspaces`` is mounted in
both containers and is world-readable, and ``/workspaces/outbox`` is where
Hermes already places files for Telegram delivery. Screenshots and pulled
files therefore go to ``HARPY_MOBILE_MEDIA_DIR`` (default
``/workspaces/outbox/mobile``) with world-readable permissions.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable, Sequence

DEFAULT_ADB_TARGET = "android:5555"
DEFAULT_MEDIA_DIR = "/workspaces/outbox/mobile"
DEFAULT_DOWNLOAD_DIR = "/sdcard/Download"
IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

Runner = Callable[..., "subprocess.CompletedProcess[bytes]"]


class AdbError(RuntimeError):
    """Raised when an ADB command fails or the emulator is unreachable."""


def adb_target() -> str:
    """Return the configured ADB serial (``host:port``)."""
    return os.environ.get("HARPY_ADB_TARGET", DEFAULT_ADB_TARGET).strip() or DEFAULT_ADB_TARGET


DEFAULT_ANDROID_USER_HOME = "/opt/data/.android"


def android_user_home() -> Path:
    """Return the directory where adb stores its RSA keypair."""
    configured = os.environ.get("ANDROID_USER_HOME", "").strip()
    return Path(configured or DEFAULT_ANDROID_USER_HOME)


def adb_environment() -> dict[str, str]:
    """Return an environment that pins adb's key directory.

    Debian's adb (android-tools-adb 34.x) ignores ``ANDROID_USER_HOME`` and
    stores ``adbkey`` in ``$HOME/.android``. Newer adb releases honor
    ``ANDROID_USER_HOME``. Setting both, plus ``ADB_VENDOR_KEYS``, keeps the
    keypair in the persistent ``adb_keys`` volume regardless of the caller's
    ``$HOME`` (for example when adb runs as root).
    """
    env = dict(os.environ)
    key_dir = android_user_home()
    env["ANDROID_USER_HOME"] = str(key_dir)
    env["HOME"] = str(key_dir.parent) if key_dir.name == ".android" else env.get("HOME", str(key_dir.parent))
    vendor = env.get("ADB_VENDOR_KEYS", "")
    entries = [item for item in vendor.split(":") if item]
    if str(key_dir) not in entries:
        entries.insert(0, str(key_dir))
    env["ADB_VENDOR_KEYS"] = ":".join(entries)
    return env


def media_dir() -> Path:
    """Return the directory shared with the worker for Telegram media."""
    return Path(os.environ.get("HARPY_MOBILE_MEDIA_DIR", DEFAULT_MEDIA_DIR))


def safe_filename(name: str, fallback: str = "file") -> str:
    """Return a filesystem-safe basename without directory components."""
    base = PurePosixPath(name.replace("\\", "/")).name
    cleaned = _SAFE_NAME_RE.sub("_", base).strip("._")
    return cleaned or fallback


def media_directive(path: Path) -> str:
    """Return the reply directive the worker turns into a Telegram upload."""
    prefix = "MEDIA" if path.suffix.lower() in IMAGE_SUFFIXES else "MEDIA_DOC"
    return f"{prefix}:{path}"


def _timestamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _prepare_media_dir(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    try:
        directory.chmod(0o755)
    except PermissionError:
        pass


def _unique_path(directory: Path, name: str) -> Path:
    candidate = directory / name
    if not candidate.exists():
        return candidate
    stem, suffix = candidate.stem, candidate.suffix
    index = 1
    while True:
        candidate = directory / f"{stem}-{index}{suffix}"
        if not candidate.exists():
            return candidate
        index += 1


@dataclass(frozen=True)
class RemoteFile:
    """One file listed on the device."""

    name: str
    modified: str
    size: int | None

    def as_dict(self) -> dict[str, object]:
        return {"name": self.name, "modified": self.modified, "size": self.size}


class AdbClient:
    """Small synchronous ADB wrapper bound to one network serial."""

    def __init__(
        self,
        target: str | None = None,
        runner: Runner | None = None,
        adb_binary: str = "adb",
        timeout_seconds: float = 60.0,
    ) -> None:
        self.target = target or adb_target()
        self._runner = runner or subprocess.run
        self._adb = adb_binary
        self._timeout = timeout_seconds

    def _run(self, args: Sequence[str], timeout: float | None = None) -> "subprocess.CompletedProcess[bytes]":
        try:
            return self._runner(
                [self._adb, *args],
                capture_output=True,
                timeout=timeout or self._timeout,
                check=False,
                env=adb_environment(),
            )
        except FileNotFoundError:
            raise AdbError("adb binary not found in PATH") from None
        except subprocess.TimeoutExpired:
            raise AdbError(f"adb {' '.join(args[:2])} timed out") from None

    def device_state(self) -> str | None:
        """Return the state of ``target`` in ``adb devices`` (``device``, ``offline``...)."""
        result = self._run(["devices"])
        if result.returncode != 0:
            raise AdbError("adb devices failed")
        for line in result.stdout.decode("utf-8", "replace").splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[0] == self.target:
                return parts[1]
        return None

    def ensure_connected(self, attempts: int = 3, delay_seconds: float = 2.0) -> str:
        """Connect idempotently to the emulator and return its serial."""
        last_output = ""
        for attempt in range(max(1, attempts)):
            if self.device_state() == "device":
                return self.target
            result = self._run(["connect", self.target])
            last_output = (result.stdout + result.stderr).decode("utf-8", "replace").strip()
            if self.device_state() == "device":
                return self.target
            if attempt < attempts - 1:
                time.sleep(delay_seconds)
        raise AdbError(f"ADB target {self.target} unavailable: {last_output or 'not listed'}")

    def shell(self, *command: str) -> str:
        """Run ``adb shell`` and return stdout as text."""
        result = self._run(["-s", self.target, "shell", *command])
        if result.returncode != 0:
            raise AdbError(f"adb shell failed: {result.stderr.decode('utf-8', 'replace').strip()}")
        return result.stdout.decode("utf-8", "replace")

    def screencap(self) -> bytes:
        """Capture the screen as PNG bytes."""
        result = self._run(["-s", self.target, "exec-out", "screencap", "-p"])
        if result.returncode != 0 or not result.stdout.startswith(b"\x89PNG"):
            raise AdbError("adb screencap did not return a PNG image")
        return result.stdout

    def ui_dump(self) -> str:
        """Return the current UI hierarchy XML (empty string when unavailable)."""
        result = self._run(["-s", self.target, "exec-out", "uiautomator", "dump", "/dev/tty"])
        if result.returncode != 0:
            return ""
        text = result.stdout.decode("utf-8", "replace")
        start = text.find("<?xml")
        if start < 0:
            start = text.find("<hierarchy")
        return text[start:] if start >= 0 else ""

    def list_files(self, remote_dir: str = DEFAULT_DOWNLOAD_DIR, limit: int = 20) -> list[RemoteFile]:
        """List files in ``remote_dir`` sorted by modification time (newest first)."""
        if limit <= 0:
            raise ValueError("limit must be > 0")
        quoted = "'" + remote_dir.replace("'", "'\\''") + "'"
        output = self.shell(f"ls -ltp {quoted}")
        files: list[RemoteFile] = []
        for line in output.splitlines():
            parts = line.split(None, 7)
            if len(parts) < 8 or not parts[0].startswith("-") or line.endswith("/"):
                continue
            try:
                size: int | None = int(parts[4])
            except ValueError:
                size = None
            files.append(RemoteFile(name=parts[7], modified=" ".join(parts[5:7]), size=size))
            if len(files) >= limit:
                break
        return files

    def pull(self, remote_path: str, destination: Path) -> Path:
        """Copy ``remote_path`` from the device to ``destination``."""
        result = self._run(["-s", self.target, "pull", remote_path, str(destination)], timeout=300.0)
        if result.returncode != 0 or not destination.is_file():
            raise AdbError(f"adb pull failed: {result.stderr.decode('utf-8', 'replace').strip()}")
        return destination


def mobilerun_available() -> bool:
    """Return True when mobilerun can be imported in this interpreter."""
    try:
        import mobilerun  # noqa: F401
    except Exception:
        return False
    return True


def mobilerun_screenshot(target: str) -> bytes | None:
    """Capture a screenshot through mobilerun, or return None to fall back to ADB."""
    try:
        import asyncio

        from mobilerun_core import AsyncMobilerun  # type: ignore[import-not-found]

        async def capture() -> bytes:
            async with AsyncMobilerun() as mr:
                device = await mr.connect(target)
                async with device:
                    return await device.screenshot_bytes()

        data = asyncio.run(capture())
    except Exception:
        return None
    return data if isinstance(data, bytes) and data.startswith(b"\x89PNG") else None


def save_screenshot(
    client: AdbClient,
    name: str | None = None,
    directory: Path | None = None,
    prefer_mobilerun: bool = True,
) -> dict[str, object]:
    """Save a screenshot to the shared media directory and return its directive."""
    target_dir = directory or media_dir()
    _prepare_media_dir(target_dir)
    data: bytes | None = None
    source = "adb"
    if prefer_mobilerun:
        data = mobilerun_screenshot(client.target)
        if data is not None:
            source = "mobilerun"
    if data is None:
        data = client.screencap()
    filename = safe_filename(name, "screenshot") if name else f"screenshot-{_timestamp()}"
    if not filename.lower().endswith(".png"):
        filename += ".png"
    path = _unique_path(target_dir, filename)
    path.write_bytes(data)
    path.chmod(0o644)
    return {
        "path": str(path),
        "directive": media_directive(path),
        "source": source,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def pull_to_media(
    client: AdbClient,
    remote_path: str,
    name: str | None = None,
    directory: Path | None = None,
) -> dict[str, object]:
    """Pull a device file into the shared media directory and return its directive."""
    remote = remote_path.strip()
    if not remote.startswith("/"):
        raise ValueError("remote path must be absolute, for example /sdcard/Download/receipt.pdf")
    target_dir = directory or media_dir()
    _prepare_media_dir(target_dir)
    filename = safe_filename(name or PurePosixPath(remote).name, f"download-{_timestamp()}")
    path = _unique_path(target_dir, filename)
    client.pull(remote, path)
    path.chmod(0o644)
    return {
        "path": str(path),
        "directive": media_directive(path),
        "remote_path": remote,
        "bytes": path.stat().st_size,
    }


def adb_binary_path() -> str | None:
    """Return the resolved adb binary path, if installed."""
    return shutil.which("adb")
