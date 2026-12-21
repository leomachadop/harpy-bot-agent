"""Host power_watcher.ps1 behavior with fake docker/shutdown and a local HTTP server."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
WATCHER = REPO_ROOT / "scripts" / "host" / "power_watcher.ps1"
REQUEST_ID = "12345678-1234-4123-8123-123456789abc"
OTHER_REQUEST_ID = "87654321-4321-4321-8321-cba987654321"
API_TOKEN = "test-power-api-token-secret"


def _powershell_executable() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


def _expected_shutdown_call() -> str:
    return "FAKE-SHUTDOWN /s /t 15" if os.name == "nt" else "FAKE-SHUTDOWN -h now"


def _available_powershells() -> list[tuple[str, str]]:
    shells: list[tuple[str, str]] = []
    if os.name == "nt":
        ps51 = shutil.which("powershell")
        if ps51:
            shells.append(("Windows PowerShell 5.1", ps51))
    pwsh = shutil.which("pwsh")
    if pwsh:
        shells.append(("PowerShell 7+", pwsh))
    return shells


def test_power_watcher_powershell_syntax_is_valid():
    shells = _available_powershells()
    if not shells:
        pytest.skip("PowerShell is not installed")
    command = (
        "$tokens = $null; $errors = $null; "
        "[System.Management.Automation.Language.Parser]::ParseFile($env:HARPY_PS_FILE, [ref]$tokens, [ref]$errors) | Out-Null; "
        "if ($errors -and $errors.Count -gt 0) { $errors | ForEach-Object { Write-Output $_.Message }; exit 1 }"
    )
    for shell_name, exe in shells:
        env = dict(os.environ, HARPY_PS_FILE=str(WATCHER))
        result = subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", *(["-ExecutionPolicy", "Bypass"] if os.name == "nt" else []), "-Command", command],
            capture_output=True,
            text=True,
            env=env,
            timeout=90,
        )
        assert result.returncode == 0, f"{shell_name}: {result.stdout}{result.stderr}"


class _RecordingHandler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - stdlib handler name
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length).decode("utf-8") if length else ""
        statuses = self.server.statuses  # type: ignore[attr-defined]
        status = statuses.pop(0) if statuses else 200
        self.server.requests.append(  # type: ignore[attr-defined]
            {
                "path": self.path,
                "headers": {key.lower(): value for key, value in self.headers.items()},
                "body": json.loads(body) if body else None,
            }
        )
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok": true}')

    def log_message(self, *args):  # noqa: D401 - silence access logs
        return


class LocalPowerApi:
    def __init__(self, statuses: list[int] | None = None):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
        self.server.requests = []  # type: ignore[attr-defined]
        self.server.statuses = list(statuses or [])  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def requests(self) -> list[dict]:
        return self.server.requests  # type: ignore[attr-defined]

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> "LocalPowerApi":
        self.thread.start()
        return self

    def __exit__(self, *exc_info: object) -> bool:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        return False


def _install_fake_docker(bin_dir: Path) -> None:
    if os.name == "nt":
        content = (
            b"@echo off\r\n"
            b"echo FAKE-DOCKER %*>>\"%HARPY_FAKE_DOCKER_LOG%\"\r\n"
            b"if \"%HARPY_FAKE_DOCKER_EXIT%\"==\"\" exit /b 0\r\n"
            b"exit /b %HARPY_FAKE_DOCKER_EXIT%\r\n"
        )
        (bin_dir / "docker.cmd").write_bytes(content)
    else:
        content = (
            "#!/bin/sh\n"
            "printf 'FAKE-DOCKER %s\\n' \"$*\" >> \"$HARPY_FAKE_DOCKER_LOG\"\n"
            "exit \"${HARPY_FAKE_DOCKER_EXIT:-0}\"\n"
        )
        path = bin_dir / "docker"
        path.write_text(content, encoding="ascii")
        path.chmod(0o755)


def _install_fake_shutdown(path: Path) -> None:
    if os.name == "nt":
        content = (
            b"@echo off\r\n"
            b"echo FAKE-SHUTDOWN %*>>\"%HARPY_FAKE_SHUTDOWN_LOG%\"\r\n"
            b"if \"%HARPY_FAKE_SHUTDOWN_EXIT%\"==\"\" exit /b 0\r\n"
            b"exit /b %HARPY_FAKE_SHUTDOWN_EXIT%\r\n"
        )
        path.write_bytes(content)
    else:
        path.write_text(
            "#!/bin/sh\n"
            "printf 'FAKE-SHUTDOWN %s\\n' \"$*\" >> \"$HARPY_FAKE_SHUTDOWN_LOG\"\n"
            "exit \"${HARPY_FAKE_SHUTDOWN_EXIT:-0}\"\n",
            encoding="ascii",
        )
        path.chmod(0o755)


class WatcherEnv:
    def __init__(self, tmp_path: Path, api_url: str = "http://127.0.0.1:9"):
        self.tmp_path = tmp_path
        self.power_dir = tmp_path / "power"
        self.power_dir.mkdir()
        self.stack_dir = tmp_path / "stack"
        self.stack_dir.mkdir()
        self.compose_file = self.stack_dir / "docker-compose.yml"
        self.compose_file.write_text("services: {}\n", encoding="utf-8")
        self.log_file = tmp_path / "logs" / "power-watcher.log"
        self.docker_log = tmp_path / "docker-calls.log"
        self.shutdown_log = tmp_path / "shutdown-calls.log"
        self.fake_bin = tmp_path / "bin"
        self.fake_bin.mkdir()
        _install_fake_docker(self.fake_bin)
        self.fake_shutdown = tmp_path / ("shutdown.cmd" if os.name == "nt" else "shutdown")
        _install_fake_shutdown(self.fake_shutdown)
        self.env_updates = {
            "PATH": str(self.fake_bin) + os.pathsep + os.environ.get("PATH", ""),
            "HARPY_FAKE_DOCKER_LOG": str(self.docker_log),
            "HARPY_FAKE_SHUTDOWN_LOG": str(self.shutdown_log),
            "HARPY_POWER_API_URL": api_url,
            "HARPY_POWER_API_TOKEN": API_TOKEN,
            "HARPY_POWER_DIR": str(self.power_dir),
            "HARPY_COMPOSE_DIR": str(self.stack_dir),
            "HARPY_COMPOSE_FILE": str(self.compose_file),
            "HARPY_POWER_ON_API_ERROR": "continue",
            "DRY_RUN": "0",
        }

    def set_env(self, **updates: str) -> None:
        self.env_updates.update({key: str(value) for key, value in updates.items()})

    def write_shutdown_request(
        self,
        *,
        request_id: str = REQUEST_ID,
        requested_at: int | None = None,
        ttl_seconds: int = 60,
    ) -> Path:
        if requested_at is None:
            requested_at = int(time.time())
        path = self.power_dir / "shutdown-request.json"
        path.write_text(
            json.dumps(
                {
                    "request_id": request_id,
                    "requested_at": requested_at,
                    "ttl_seconds": ttl_seconds,
                }
            ),
            encoding="utf-8",
        )
        return path

    def write_cancel_request(self, request_id: str = REQUEST_ID) -> Path:
        path = self.power_dir / "cancel-request.json"
        path.write_text(
            json.dumps({"request_id": request_id, "cancelled_at": int(time.time())}),
            encoding="utf-8",
        )
        return path

    def command(
        self, *extra: str, cancel_window: int = 0, once: bool = True
    ) -> tuple[list[str], dict[str, str]]:
        exe = _powershell_executable()
        assert exe is not None
        env = dict(os.environ)
        for key in (
            "HARPY_POWER_API_URL",
            "HARPY_POWER_API_TOKEN",
            "HARPY_POWER_DIR",
            "HARPY_COMPOSE_DIR",
            "HARPY_COMPOSE_FILE",
            "HARPY_POWER_ON_API_ERROR",
            "DRY_RUN",
            "HARPY_FAKE_DOCKER_EXIT",
            "HARPY_FAKE_DOCKER_LOG",
            "HARPY_FAKE_SHUTDOWN_EXIT",
            "HARPY_FAKE_SHUTDOWN_LOG",
        ):
            env.pop(key, None)
        env.update(self.env_updates)
        prefix = [exe, "-NoProfile", "-NonInteractive"]
        if os.name == "nt":
            prefix += ["-ExecutionPolicy", "Bypass"]
        args = prefix + [
            "-File",
            str(WATCHER),
            *(["-Once"] if once else []),
            "-CancelWindowSeconds",
            str(cancel_window),
            "-CancelPollSeconds",
            "1",
            "-PollSeconds",
            "1",
            "-ShutdownExe",
            str(self.fake_shutdown),
            "-LogFile",
            str(self.log_file),
            "-EnvFile",
            str(self.tmp_path / "missing.env"),
            *extra,
        ]
        return args, env

    def run(self, *extra: str, cancel_window: int = 0) -> subprocess.CompletedProcess:
        args, env = self.command(*extra, cancel_window=cancel_window)
        return subprocess.run(args, capture_output=True, text=True, env=env, timeout=90)

    def log(self) -> str:
        return self.log_file.read_text(encoding="utf-8") if self.log_file.exists() else ""

    def docker_calls(self) -> str:
        return self.docker_log.read_text(encoding="utf-8") if self.docker_log.exists() else ""

    def shutdown_calls(self) -> str:
        return self.shutdown_log.read_text(encoding="utf-8") if self.shutdown_log.exists() else ""


def _watcher_env(tmp_path: Path, api_url: str = "http://127.0.0.1:9") -> WatcherEnv:
    if _powershell_executable() is None:
        pytest.skip("PowerShell is not installed")
    return WatcherEnv(tmp_path, api_url)


def test_power_watcher_daemon_keeps_polling_after_expired_and_malformed_requests(tmp_path):
    with LocalPowerApi() as api:
        watcher = _watcher_env(tmp_path, api.url)
        watcher.write_shutdown_request(requested_at=int(time.time()) - 120)
        args, env = watcher.command(once=False)
        process = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            deadline = time.time() + 20
            while time.time() < deadline and "shutdown-request expired" not in watcher.log():
                time.sleep(0.1)
            assert "shutdown-request expired" in watcher.log()
            # Discarding a TTL-expired request must not end the daemon loop.
            time.sleep(1.5)
            assert process.poll() is None

            (watcher.power_dir / "shutdown-request.json").write_text("{not-json", encoding="utf-8")
            deadline = time.time() + 20
            while time.time() < deadline and "Invalid shutdown-request.json" not in watcher.log():
                time.sleep(0.1)
            assert "Invalid shutdown-request.json" in watcher.log()
            time.sleep(1.5)
            assert process.poll() is None

            watcher.write_shutdown_request()
            deadline = time.time() + 20
            while time.time() < deadline and "OS shutdown requested" not in watcher.log():
                time.sleep(0.1)
            assert "OS shutdown requested" in watcher.log()
            assert [request["path"] for request in api.requests] == ["/power/schedule-off"]
            assert process.poll() is None
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


def test_power_watcher_trims_trailing_slash_in_api_url(tmp_path):
    with LocalPowerApi() as api:
        watcher = _watcher_env(tmp_path, api.url + "/")
        watcher.write_shutdown_request()

        result = watcher.run()

        assert result.returncode == 0, result.stdout + result.stderr
        assert [request["path"] for request in api.requests] == ["/power/schedule-off"]
        log = watcher.log()
        assert "//power" not in log
        assert "Power API POST /power/schedule-off succeeded" in log


def test_power_watcher_expired_request_is_removed_without_action(tmp_path):
    watcher = _watcher_env(tmp_path)
    request_path = watcher.write_shutdown_request(requested_at=int(time.time()) - 120)

    result = watcher.run()

    assert result.returncode == 0, result.stdout + result.stderr
    assert not request_path.exists()
    assert watcher.docker_calls() == ""
    assert watcher.shutdown_calls() == ""
    assert "shutdown-request expired" in watcher.log()
    assert REQUEST_ID in watcher.log()


def test_power_watcher_malformed_request_is_removed_without_action(tmp_path):
    watcher = _watcher_env(tmp_path)
    request_path = watcher.power_dir / "shutdown-request.json"
    request_path.write_text("{not-json", encoding="utf-8")

    result = watcher.run()

    assert result.returncode == 0, result.stdout + result.stderr
    assert not request_path.exists()
    assert watcher.docker_calls() == ""
    assert watcher.shutdown_calls() == ""
    assert "Invalid shutdown-request.json" in watcher.log()


def test_power_watcher_success_stops_stack_schedules_outage_and_shuts_down(tmp_path):
    with LocalPowerApi() as api:
        watcher = _watcher_env(tmp_path, api.url)
        request_path = watcher.write_shutdown_request()

        result = watcher.run()

        assert result.returncode == 0, result.stdout + result.stderr
        assert not request_path.exists()
        docker_calls = watcher.docker_calls()
        assert "compose" in docker_calls
        assert "stop" in docker_calls
        assert str(watcher.stack_dir) in docker_calls
        assert len(api.requests) == 1
        request = api.requests[0]
        assert request["path"] == "/power/schedule-off"
        assert request["headers"]["authorization"] == f"Bearer {API_TOKEN}"
        assert request["body"] == {"request_id": REQUEST_ID, "delay_seconds": 180}
        shutdown_calls = watcher.shutdown_calls()
        assert _expected_shutdown_call() in shutdown_calls
        log = watcher.log()
        assert "OS shutdown requested" in log
        assert API_TOKEN not in log
        assert API_TOKEN not in result.stdout + result.stderr


def test_power_watcher_cancel_during_window_aborts_before_docker_http_and_shutdown(tmp_path):
    with LocalPowerApi() as api:
        watcher = _watcher_env(tmp_path, api.url)
        request_path = watcher.write_shutdown_request()
        args, env = watcher.command(cancel_window=4)
        process = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            deadline = time.time() + 15
            while time.time() < deadline and not watcher.log().count("shutdown-request accepted"):
                time.sleep(0.1)
            cancel_path = watcher.write_cancel_request()
            stdout, stderr = process.communicate(timeout=30)
        finally:
            if process.poll() is None:
                process.kill()

        assert process.returncode == 0, stdout + stderr
        assert not request_path.exists()
        assert not cancel_path.exists()
        assert watcher.docker_calls() == ""
        assert api.requests == []
        assert watcher.shutdown_calls() == ""
        assert "Power-off cancelled during the cancel window" in watcher.log()


def test_power_watcher_docker_compose_stop_failure_does_not_call_api_or_shutdown(tmp_path):
    with LocalPowerApi() as api:
        watcher = _watcher_env(tmp_path, api.url)
        watcher.set_env(HARPY_FAKE_DOCKER_EXIT="1")
        request_path = watcher.write_shutdown_request()

        result = watcher.run()

        assert result.returncode == 0, result.stdout + result.stderr
        assert not request_path.exists()
        assert "compose" in watcher.docker_calls()
        assert api.requests == []
        assert watcher.shutdown_calls() == ""
        log = watcher.log()
        assert "docker compose stop failed (exit code 1)" in log
        assert "not calling schedule-off and not shutting down" in log


def test_power_watcher_api_error_continue_still_shuts_down(tmp_path):
    with LocalPowerApi([500]) as api:
        watcher = _watcher_env(tmp_path, api.url)
        watcher.write_shutdown_request()

        result = watcher.run()

        assert result.returncode == 0, result.stdout + result.stderr
        assert len(api.requests) == 1
        assert api.requests[0]["path"] == "/power/schedule-off"
        assert _expected_shutdown_call() in watcher.shutdown_calls()
        assert "HARPY_POWER_ON_API_ERROR=continue" in watcher.log()


def test_power_watcher_api_error_abort_skips_shutdown(tmp_path):
    with LocalPowerApi([500]) as api:
        watcher = _watcher_env(tmp_path, api.url)
        watcher.set_env(HARPY_POWER_ON_API_ERROR="abort")
        watcher.write_shutdown_request()

        result = watcher.run()

        assert result.returncode == 0, result.stdout + result.stderr
        assert len(api.requests) == 1
        assert watcher.shutdown_calls() == ""
        assert "HARPY_POWER_ON_API_ERROR=abort" in watcher.log()


def test_power_watcher_api_unreachable_continue_still_shuts_down(tmp_path):
    watcher = _watcher_env(tmp_path, "http://127.0.0.1:9")
    watcher.write_shutdown_request()

    result = watcher.run()

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Power API POST /power/schedule-off failed" in watcher.log()
    assert _expected_shutdown_call() in watcher.shutdown_calls()


def test_power_watcher_shutdown_failure_calls_cancel_off_with_same_request_id(tmp_path):
    with LocalPowerApi([200, 200]) as api:
        watcher = _watcher_env(tmp_path, api.url)
        watcher.set_env(HARPY_FAKE_SHUTDOWN_EXIT="2")
        watcher.write_shutdown_request()

        result = watcher.run()

        assert result.returncode == 0, result.stdout + result.stderr
        assert [request["path"] for request in api.requests] == [
            "/power/schedule-off",
            "/power/cancel-off",
        ]
        assert api.requests[1]["headers"]["authorization"] == f"Bearer {API_TOKEN}"
        assert api.requests[1]["body"] == {"request_id": REQUEST_ID}
        log = watcher.log()
        assert "OS shutdown command failed (exit code 2)" in log
        assert "Cancel-off sent after shutdown failure" in log
        assert _expected_shutdown_call() in watcher.shutdown_calls()


def test_power_watcher_dry_run_logs_everything_without_side_effects(tmp_path):
    with LocalPowerApi() as api:
        watcher = _watcher_env(tmp_path, api.url)
        watcher.set_env(DRY_RUN="1")
        request_path = watcher.write_shutdown_request()

        result = watcher.run()

        assert result.returncode == 0, result.stdout + result.stderr
        assert not request_path.exists()
        assert watcher.docker_calls() == ""
        assert watcher.shutdown_calls() == ""
        assert api.requests == []
        log = watcher.log()
        assert "Mode=DRY_RUN" in log
        assert "DRY_RUN: would run: docker compose" in log
        assert "stop" in log
        assert f"DRY_RUN: would POST {api.url}/power/schedule-off" in log
        assert "Authorization: Bearer <redacted>" in log
        assert '"request_id":"' + REQUEST_ID + '"' in log
        assert '"delay_seconds":180' in log
        assert "DRY_RUN: would run OS shutdown:" in log
        assert API_TOKEN not in log
        assert API_TOKEN not in result.stdout + result.stderr


def test_power_watcher_cleans_stale_cancel_request_for_other_id(tmp_path):
    with LocalPowerApi() as api:
        watcher = _watcher_env(tmp_path, api.url)
        watcher.write_shutdown_request()
        stale_cancel = watcher.write_cancel_request(OTHER_REQUEST_ID)

        result = watcher.run()

        assert result.returncode == 0, result.stdout + result.stderr
        assert not stale_cancel.exists()
        assert len(api.requests) == 1
        assert api.requests[0]["path"] == "/power/schedule-off"
        assert "Removed stale cancel-request.json" in watcher.log()
