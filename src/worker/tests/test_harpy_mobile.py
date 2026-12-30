from __future__ import annotations

import importlib
import json
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILL_DIR = REPO_ROOT / "docker" / "hermes" / "skills" / "harpy-mobile"
SCRIPTS_DIR = SKILL_DIR / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

lock = importlib.import_module("harpy_mobile.lock")
checkpoint = importlib.import_module("harpy_mobile.checkpoint")
client = importlib.import_module("harpy_mobile.client")
cli = importlib.import_module("mobile_cli")

UI_CART = (
    '<?xml version="1.0"?><hierarchy><node text="10:42" bounds="[0,0][10,10]"/>'
    '<node text="Pizza Margherita" bounds="[0,10][10,20]"/>'
    '<node text="Total R$ 89,90" bounds="[0,20][10,30]"/></hierarchy>'
)
UI_CHANGED = UI_CART.replace("89,90", "99,90")
PNG = b"\x89PNG\r\n\x1a\n" + b"fake"
T0 = datetime(2026, 12, 25, 20, 0, tzinfo=timezone.utc)


class FakeRunner:
    """Simulate adb by recording calls and returning scripted results."""

    def __init__(self, connected: bool = True, connect_after: int = 0) -> None:
        self.calls: list[list[str]] = []
        self.connected = connected
        self.connect_after = connect_after
        self.connect_calls = 0
        self.pull_ok = True
        self.listing = (
            "total 12\n"
            "-rw-rw---- 1 root sdcard_rw 1234 2026-12-25 10:00 receipt.pdf\n"
            "drwxrwx--x 2 root sdcard_rw 3452 2026-12-24 09:00 old folder\n"
            "-rw-rw---- 1 root sdcard_rw 99 2026-12-24 08:00 photo.jpg\n"
        )

    def __call__(self, cmd, capture_output=True, timeout=None, check=False, env=None):
        args = cmd[1:]
        self.calls.append(args)
        out, err, code = b"", b"", 0
        if args == ["devices"]:
            ready = self.connect_calls >= self.connect_after
            state = "device" if ready else "offline"
            listed = self.connected or self.connect_calls > 0
            out = b"List of devices attached\n" + (f"android:5555\t{state}\n".encode() if listed else b"")
        elif args[:1] == ["connect"]:
            self.connect_calls += 1
            out = b"connected to android:5555\n"
        elif "exec-out" in args and "screencap" in args:
            out = PNG
        elif "uiautomator" in args:
            out = b"UI hierchary dumped to: /dev/tty" + UI_CART.encode()
        elif "shell" in args:
            out = self.listing.encode()
        elif "pull" in args:
            if self.pull_ok:
                Path(args[-1]).write_bytes(b"%PDF-1.4 receipt")
            else:
                code, err = 1, b"adb: error: remote object does not exist"
        return subprocess.CompletedProcess(cmd, code, out, err)


@pytest.fixture(autouse=True)
def mobile_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HARPY_MOBILE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HARPY_MOBILE_MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setenv("HARPY_ADB_TARGET", "android:5555")
    monkeypatch.setenv("HARPY_MOBILE_NOVNC_URL", "http://10.0.0.5:6080")
    monkeypatch.setattr(client, "mobilerun_screenshot", lambda target: None)
    return tmp_path


def make_client(runner: FakeRunner) -> "client.AdbClient":
    return client.AdbClient(runner=runner)


# --- lock -------------------------------------------------------------------

def test_lock_acquires_and_releases(tmp_path: Path) -> None:
    path = tmp_path / "state" / ".lock"
    with lock.emulator_lock(1, path=path):
        assert "pid=" in path.read_text()
    with lock.emulator_lock(0, path=path):
        pass


def test_lock_times_out_when_held_by_another_process(tmp_path: Path) -> None:
    path = tmp_path / "state" / ".lock"
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl,sys,time; f=open(sys.argv[1],'a+'); fcntl.flock(f, fcntl.LOCK_EX); print('held', flush=True); time.sleep(5)",
         str(path.parent.mkdir(parents=True) or path)],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        started = time.monotonic()
        with pytest.raises(lock.EmulatorBusyError):
            with lock.emulator_lock(0.5, poll_interval=0.05, path=path):
                pass
        assert time.monotonic() - started >= 0.5
    finally:
        holder.kill()
        holder.wait()
    with lock.emulator_lock(1, path=path):
        pass


def test_lock_waits_until_released_by_thread(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    order: list[str] = []

    def first() -> None:
        with lock.emulator_lock(2, path=path):
            order.append("first-in")
            time.sleep(0.3)
            order.append("first-out")

    thread = threading.Thread(target=first)
    with lock.emulator_lock(2, path=path):
        thread.start()
        time.sleep(0.1)
    thread.join()
    assert order == ["first-in", "first-out"]


def test_lock_rejects_negative_timeout(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        with lock.emulator_lock(-1, path=tmp_path / ".lock"):
            pass


# --- checkpoints ------------------------------------------------------------

def create_checkpoint(**kwargs):
    params = dict(app="iFood", summary="1x Pizza - R$ 89,90", ui_xml=UI_CART,
                  expected_total="89,90", now=T0)
    params.update(kwargs)
    return checkpoint.create(**params)


def test_checkpoint_create_persists_pending_json(tmp_path: Path) -> None:
    data = create_checkpoint(screenshot_path="/workspaces/outbox/mobile/a.png")
    stored = json.loads((tmp_path / "state" / f"{data['action_id']}.json").read_text())
    assert stored["status"] == "pending"
    assert stored["novnc_url"] == "http://10.0.0.5:6080"
    assert stored["expires_at"] == "2026-12-25T20:10:00+00:00"
    assert stored["expected_screen_fingerprint"] == checkpoint.screen_fingerprint(UI_CART)


def test_checkpoint_confirm_then_execute_blocks_replay() -> None:
    data = create_checkpoint()
    aid = data["action_id"]
    confirmed = checkpoint.confirm(aid, UI_CART, now=T0 + timedelta(minutes=2))
    assert confirmed["status"] == "pending" and confirmed["confirmed_at"]
    done = checkpoint.mark_executed(aid, now=T0 + timedelta(minutes=3))
    assert done["status"] == "executed"
    with pytest.raises(checkpoint.CheckpointError, match="executed"):
        checkpoint.confirm(aid, UI_CART, now=T0 + timedelta(minutes=3))
    with pytest.raises(checkpoint.CheckpointError):
        checkpoint.mark_executed(aid, now=T0 + timedelta(minutes=3))


def test_checkpoint_execute_requires_confirmation() -> None:
    aid = create_checkpoint()["action_id"]
    with pytest.raises(checkpoint.CheckpointError, match="not confirmed"):
        checkpoint.mark_executed(aid, now=T0)


def test_checkpoint_expires_after_ttl() -> None:
    aid = create_checkpoint()["action_id"]
    with pytest.raises(checkpoint.CheckpointError, match="expired"):
        checkpoint.confirm(aid, UI_CART, now=T0 + timedelta(seconds=601))
    assert checkpoint.get(aid)["status"] == "expired"


def test_checkpoint_screen_change_blocks_execution() -> None:
    aid = create_checkpoint()["action_id"]
    with pytest.raises(checkpoint.CheckpointError, match="expected total not found"):
        checkpoint.confirm(aid, UI_CHANGED, now=T0 + timedelta(minutes=1))
    assert checkpoint.get(aid, now=T0)["status"] == "pending"


def test_checkpoint_fingerprint_used_without_text_expectations() -> None:
    aid = create_checkpoint(expected_total=None)["action_id"]
    clock_changed = UI_CART.replace("10:42", "10:55")
    assert checkpoint.confirm(aid, clock_changed, now=T0)["confirmed_at"]
    aid2 = create_checkpoint(expected_total=None)["action_id"]
    with pytest.raises(checkpoint.CheckpointError, match="screen changed"):
        checkpoint.confirm(aid2, UI_CHANGED, now=T0)


def test_checkpoint_cancel_and_cancelled_cannot_confirm() -> None:
    aid = create_checkpoint()["action_id"]
    assert checkpoint.cancel(aid, now=T0)["status"] == "cancelled"
    with pytest.raises(checkpoint.CheckpointError, match="cancelled"):
        checkpoint.confirm(aid, UI_CART, now=T0)


@pytest.mark.parametrize("bad", ["../etc", "a/b", "", "x" * 65, "a b"])
def test_checkpoint_rejects_unsafe_ids(bad: str) -> None:
    with pytest.raises(checkpoint.CheckpointError, match="invalid action_id"):
        checkpoint.load(bad)


def test_checkpoint_missing_and_invalid_inputs() -> None:
    with pytest.raises(checkpoint.CheckpointError, match="not found"):
        checkpoint.load("chk_missing")
    with pytest.raises(checkpoint.CheckpointError, match="ttl"):
        create_checkpoint(ttl_seconds=0)
    with pytest.raises(checkpoint.CheckpointError, match="summary"):
        create_checkpoint(summary="  ")
    create_checkpoint(action_id="chk_dup")
    with pytest.raises(checkpoint.CheckpointError, match="already exists"):
        create_checkpoint(action_id="chk_dup")


def test_checkpoint_list_sorted_and_empty(tmp_path: Path) -> None:
    assert checkpoint.list_checkpoints(tmp_path / "none") == []
    create_checkpoint(action_id="chk_a", now=T0)
    create_checkpoint(action_id="chk_b", now=T0 + timedelta(minutes=1))
    assert [c["action_id"] for c in checkpoint.list_checkpoints(now=T0)] == ["chk_b", "chk_a"]


# --- adb client and media ---------------------------------------------------

def test_ensure_connected_is_idempotent_when_already_connected() -> None:
    runner = FakeRunner(connected=True)
    assert make_client(runner).ensure_connected() == "android:5555"
    assert runner.connect_calls == 0


def test_ensure_connected_connects_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client.time, "sleep", lambda s: None)
    runner = FakeRunner(connected=False, connect_after=1)
    assert make_client(runner).ensure_connected() == "android:5555"
    assert runner.connect_calls == 1


def test_ensure_connected_fails_after_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client.time, "sleep", lambda s: None)
    runner = FakeRunner(connected=False, connect_after=99)
    with pytest.raises(client.AdbError, match="unavailable"):
        make_client(runner).ensure_connected(attempts=2)


def test_screenshot_saved_in_shared_media_dir_with_media_directive(tmp_path: Path) -> None:
    result = client.save_screenshot(make_client(FakeRunner()), name="cart")
    path = Path(str(result["path"]))
    assert path.parent == tmp_path / "media"
    assert path.name == "cart.png" and path.read_bytes() == PNG
    assert result["directive"] == f"MEDIA:{path}"
    assert result["source"] == "adb"
    assert path.stat().st_mode & 0o444
    second = client.save_screenshot(make_client(FakeRunner()), name="cart")
    assert Path(str(second["path"])).name == "cart-1.png"


def test_screenshot_prefers_mobilerun_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "mobilerun_screenshot", lambda target: PNG + b"mr")
    result = client.save_screenshot(make_client(FakeRunner()))
    assert result["source"] == "mobilerun"


def test_screenshot_rejects_non_png_output() -> None:
    runner = FakeRunner()
    original = runner.__call__

    def broken(cmd, **kwargs):
        result = original(cmd, **kwargs)
        if "screencap" in cmd:
            return subprocess.CompletedProcess(cmd, 0, b"error: closed", b"")
        return result

    with pytest.raises(client.AdbError, match="PNG"):
        client.save_screenshot(client.AdbClient(runner=broken))


def test_list_downloads_newest_first_skips_directories() -> None:
    files = make_client(FakeRunner()).list_files()
    assert [f.name for f in files] == ["receipt.pdf", "photo.jpg"]
    assert files[0].size == 1234
    assert len(make_client(FakeRunner()).list_files(limit=1)) == 1
    with pytest.raises(ValueError):
        make_client(FakeRunner()).list_files(limit=0)


def test_pull_receipt_returns_media_doc_directive(tmp_path: Path) -> None:
    result = client.pull_to_media(make_client(FakeRunner()), "/sdcard/Download/receipt.pdf")
    path = Path(str(result["path"]))
    assert path.parent == tmp_path / "media"
    assert result["directive"] == f"MEDIA_DOC:{path}"
    assert path.read_bytes().startswith(b"%PDF")


def test_pull_image_returns_media_directive() -> None:
    result = client.pull_to_media(make_client(FakeRunner()), "/sdcard/Download/photo.jpg")
    assert str(result["directive"]).startswith("MEDIA:")


def test_pull_sanitizes_name_and_rejects_relative_remote() -> None:
    result = client.pull_to_media(make_client(FakeRunner()), "/sdcard/Download/receipt.pdf", name="../../evil name.pdf")
    assert Path(str(result["path"])).name == "evil_name.pdf"
    with pytest.raises(ValueError, match="absolute"):
        client.pull_to_media(make_client(FakeRunner()), "receipt.pdf")


def test_pull_failure_raises() -> None:
    runner = FakeRunner()
    runner.pull_ok = False
    with pytest.raises(client.AdbError, match="pull failed"):
        client.pull_to_media(make_client(runner), "/sdcard/Download/missing.pdf")


def test_media_dir_is_under_workspaces_outbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HARPY_MOBILE_MEDIA_DIR")
    assert client.media_dir() == Path("/workspaces/outbox/mobile")


# --- CLI --------------------------------------------------------------------

def run_cli(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, *argv: str, runner: FakeRunner | None = None):
    fake = runner or FakeRunner()
    monkeypatch.setattr(client.AdbClient, "_runner_default", fake, raising=False)
    monkeypatch.setattr(client.subprocess, "run", fake)
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def test_cli_screenshot_and_pull(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    code, out = run_cli(monkeypatch, capsys, "screenshot")
    assert code == 0 and out["directive"].startswith("MEDIA:")
    code, out = run_cli(monkeypatch, capsys, "downloads")
    assert code == 0 and out["files"][0]["name"] == "receipt.pdf"
    code, out = run_cli(monkeypatch, capsys, "pull", "receipt.pdf")
    assert code == 0 and out["directive"].startswith("MEDIA_DOC:")
    assert out["remote_path"] == "/sdcard/Download/receipt.pdf"


def test_cli_checkpoint_flow(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    code, out = run_cli(monkeypatch, capsys, "checkpoint-create", "--app", "iFood",
                        "--summary", "Pizza R$ 89,90", "--expected-total", "89,90")
    assert code == 0 and out["checkpoint"]["status"] == "pending"
    aid = out["checkpoint"]["action_id"]
    code, out = run_cli(monkeypatch, capsys, "checkpoint-confirm", aid)
    assert code == 0
    code, out = run_cli(monkeypatch, capsys, "checkpoint-executed", aid)
    assert code == 0 and out["checkpoint"]["status"] == "executed"
    code, out = run_cli(monkeypatch, capsys, "checkpoint-confirm", aid)
    assert code == 1 and out["ok"] is False
    code, out = run_cli(monkeypatch, capsys, "checkpoint-list")
    assert code == 0 and len(out["checkpoints"]) == 1


def test_cli_reports_unreachable_device(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    monkeypatch.setattr(client.time, "sleep", lambda s: None)
    code, out = run_cli(monkeypatch, capsys, "screenshot", runner=FakeRunner(connected=False, connect_after=99))
    assert code == 1 and out["error_type"] == "AdbError"
    code, out = run_cli(monkeypatch, capsys, "status", runner=FakeRunner(connected=False, connect_after=99))
    assert code == 1 and out["ok"] is False


# --- packaging --------------------------------------------------------------

def test_compose_and_dockerfile_wire_mobile_stack() -> None:
    compose = (REPO_ROOT / "docker-compose.yml").read_text()
    assert "budtmo/docker-android:emulator_playstore_14.0\n" in compose
    assert "profiles:" not in compose
    assert "--profile mobile" not in compose
    assert '"127.0.0.1:6080:6080"' in compose
    assert "HARPY_VPN_BIND_IP" not in compose
    assert "android_avd_data:/home/androidusr" in compose
    assert "adb_keys:/opt/data/.android" in compose
    dockerfile = (REPO_ROOT / "docker" / "hermes" / "Dockerfile").read_text()
    assert "android-tools-adb" in dockerfile and '"mobilerun==1.0.0"' in dockerfile
    assert (SKILL_DIR / "SKILL.md").is_file()


# --- adb key persistence ----------------------------------------------------

def test_adb_environment_pins_key_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANDROID_USER_HOME", raising=False)
    monkeypatch.delenv("ADB_VENDOR_KEYS", raising=False)
    monkeypatch.setenv("HOME", "/root")
    env = client.adb_environment()
    assert env["ANDROID_USER_HOME"] == "/opt/data/.android"
    assert env["HOME"] == "/opt/data"
    assert env["ADB_VENDOR_KEYS"] == "/opt/data/.android"


def test_adb_environment_respects_configured_dir_and_keeps_vendor_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANDROID_USER_HOME", "/srv/keys/.android")
    monkeypatch.setenv("ADB_VENDOR_KEYS", "/extra/key")
    env = client.adb_environment()
    assert env["HOME"] == "/srv/keys"
    assert env["ADB_VENDOR_KEYS"] == "/srv/keys/.android:/extra/key"


def test_adb_client_passes_pinned_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", "/root")
    monkeypatch.delenv("ANDROID_USER_HOME", raising=False)
    seen: dict[str, str] = {}

    def runner(cmd, **kwargs):
        seen.update(kwargs.get("env") or {})
        return subprocess.CompletedProcess(cmd, 0, b"List of devices attached\n", b"")

    client.AdbClient(runner=runner).device_state()
    assert seen["HOME"] == "/opt/data"
    assert seen["ANDROID_USER_HOME"] == "/opt/data/.android"


def test_image_and_boot_hook_prepare_adb_key_directory() -> None:
    compose = (REPO_ROOT / "docker-compose.yml").read_text()
    assert "ANDROID_USER_HOME: /opt/data/.android" in compose
    assert "ADB_VENDOR_KEYS: /opt/data/.android" in compose
    dockerfile = (REPO_ROOT / "docker" / "hermes" / "Dockerfile").read_text()
    assert "ENV ANDROID_USER_HOME=/opt/data/.android" in dockerfile
    assert "chown 10000:10000 /opt/data/.android" in dockerfile
    assert "chmod 0700 /opt/data/.android" in dockerfile
    hook = (REPO_ROOT / "docker" / "hermes" / "50-harpy-profiles").read_text()
    assert "chown -R hermes:hermes" in hook
    assert 'chmod 0700 "$ADB_KEY_DIR"' in hook

# --- tailscale noVNC --------------------------------------------------------

WINDOWS_DIR = REPO_ROOT / "scripts" / "windows"
NOVNC_SCRIPT = WINDOWS_DIR / "tailscale-novnc.ps1"


def _android_block(compose: str) -> str:
    start = compose.index("\n  android:\n")
    end = compose.index("\n  watchtower:\n")
    return compose[start:end]


def test_android_data_partition_defaults_to_10g() -> None:
    compose = (REPO_ROOT / "docker-compose.yml").read_text()
    block = _android_block(compose)
    assert "EMULATOR_DATA_PARTITION: ${HARPY_ANDROID_DATA_PARTITION:-10240m}" in block
    env_example = (REPO_ROOT / ".env.example").read_text()
    assert "# HARPY_ANDROID_DATA_PARTITION=10240m" in env_example


def test_android_joins_addons_network_for_tailscale() -> None:
    compose = (REPO_ROOT / "docker-compose.yml").read_text()
    block = _android_block(compose)
    assert "networks:" in block
    assert "      - harpy_addons" in block
    assert "      - default" in block
    hermes = compose[compose.index("\n  hermes:\n"):compose.index("\n  docker-proxy:\n")]
    deps = hermes.split("depends_on:")[1].split("environment:")[0]
    assert "android" not in deps
    assert "tailscale" not in deps


def test_tailscale_novnc_script_publishes_dedicated_https_port() -> None:
    script = NOVNC_SCRIPT.read_text()
    assert '"--https=6080"' in script
    assert '"http://android:6080"' in script
    assert '"--bg"' in script
    assert "serve reset" not in script
    assert "https://{0}:{1}" in script
    assert "http://127.0.0.1:6080" in script


def test_windows_entrypoints_sync_and_publish_novnc() -> None:
    for name in ("run-harpy.ps1", "start-stack.ps1"):
        text = (WINDOWS_DIR / name).read_text()
        assert "tailscale-novnc.ps1" in text, name
        assert "Sync-AndroidNoVncUrl -EnvFile $envFile" in text, name
        assert "Publish-AndroidNoVnc" in text, name
    cli = (WINDOWS_DIR / "harpy-cli.ps1").read_text()
    assert "Android noVNC URL:" in cli


def test_android_entrypoint_is_restart_safe() -> None:
    compose = (REPO_ROOT / "docker-compose.yml").read_text()
    block = _android_block(compose)
    assert '    user: "0:0"' in block
    assert "      - /bin/bash" in block
    assert "      - -ceu" in block
    # Restores the root line that docker-android deletes on its first start.
    assert "grep -q '^root:' /etc/passwd" in block
    assert "root:x:0:0:root:/root:/bin/bash" in block
    assert "cat \"$$tmp_passwd\" > /etc/passwd" in block
    assert "chown 1300:1301 /dev/kvm" in block
    # Only stale lock files are removed.
    assert "rm -f /tmp/.X*-lock /tmp/.X11-unix/X*" in block
    assert "clear_avd_locks /home/androidusr/emulator" in block
    first = block.split("rm -f")[1].splitlines()[0]
    assert ".img" not in first and ".qcow2" not in first
    assert "rm -rf" not in block and "rm -r " not in block
    # Drops to androidusr with HOME/USER preserved and runs the image command.
    assert "export HOME=/home/androidusr USER=androidusr" in block
    assert "setpriv --reuid=1300 --regid=1301 --init-groups" in block
    assert "$${APP_PATH}/mixins/scripts/run.sh" in block
    assert "    command: []" in block
    # Self-contained: no host-mounted helper file (the Windows bundle only
    # ships docker-compose.yml and scripts/windows).
    assert "./" not in block.split("volumes:")[1].split("networks:")[0]


def _run_android_lock_cleanup(root: Path) -> subprocess.CompletedProcess:
    import textwrap

    home = root / "android-home"
    tmp = root / "tmp"
    home.mkdir(exist_ok=True)
    tmp.mkdir(exist_ok=True)
    block = _android_block((REPO_ROOT / "docker-compose.yml").read_text())
    script = block[block.index("        rm -f /tmp/.X*-lock"):block.index("        export HOME=")]
    script = textwrap.dedent(script)
    # Every dollar sign in the inline entrypoint must be escaped for Compose.
    assert "$" not in script.replace("$$", "")
    script = script.replace("$$", "$")
    script = script.replace("/home/androidusr", str(home))
    script = script.replace("/tmp/.X", str(tmp) + "/.X")
    result = subprocess.run(["/bin/bash", "-ceu", script], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    return result


def _write_fixture(path: Path, content: str = "keep") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def test_android_startup_clears_locks_and_preserves_avd_data(tmp_path: Path) -> None:
    home = tmp_path / "android-home"
    dirs = [
        home / "emulator",
        home / ".android/avd/standard.avd",
        home / "custom avd",
        home / "relative avd",
    ]
    preserved = []
    removed = []
    for directory in dirs:
        for name in (
            "userdata-qemu.img", "userdata-qemu.img.qcow2", "hardware-qemu.ini",
            "config.ini", "snapshots/default/snapshot.pb", "data/nested.lock",
        ):
            preserved.append(_write_fixture(directory / name))
        removed.append(_write_fixture(directory / "hardware-qemu.ini.lock", "69"))
        removed.append(_write_fixture(directory / "multiinstance.lock", ""))

    pointers = [
        _write_fixture(home / ".android/avd/default.ini",
                       "avd.ini.encoding=UTF-8\npath=" + str(dirs[0]) + "\ntarget=android-34\n"),
        _write_fixture(home / ".android/avd/custom.ini",
                       "path=" + str(dirs[2]) + "\r\ntarget=android-34"),
        _write_fixture(home / ".android/avd/relative.ini", "path.rel=../relative avd"),
        _write_fixture(home / ".android/avd/missing.ini", "path=" + str(home / "missing") + "\n"),
    ]
    preserved.extend(pointers)
    removed.extend([
        _write_fixture(tmp_path / "tmp/.X0-lock"),
        _write_fixture(tmp_path / "tmp/.X11-unix/X0"),
        _write_fixture(dirs[0] / "directory.lock/pid"),
    ])
    empty = dirs[0] / "empty.lock"
    empty.mkdir()
    removed.append(empty)
    outside = _write_fixture(tmp_path / "outside/target.lock")
    preserved.append(outside)
    link = dirs[0] / "link.lock"
    link.symlink_to(outside)
    dir_link = dirs[0] / "dirlink.lock"
    dir_link.symlink_to(outside.parent, target_is_directory=True)
    removed.extend([link, dir_link])
    inner_link = dirs[0] / "directory.lock/inner"
    inner_link.symlink_to(outside)
    removed.append(inner_link)

    for index, target in enumerate([str(outside.parent), str(home), "/", "relative"]):
        preserved.append(_write_fixture(home / f".android/avd/ignored{index}.ini", f"path={target}\n"))
    (home / "escape").symlink_to(outside.parent, target_is_directory=True)
    preserved.append(_write_fixture(home / ".android/avd/escape.ini", f"path={home / 'escape'}\n"))
    preserved.append(_write_fixture(home / "home-level.lock"))

    unsafe = _write_fixture(dirs[0] / "unexpected.lock/userdata.img")
    preserved.extend([unsafe, _write_fixture(dirs[0] / "unexpected.lock/pid")])
    nested = _write_fixture(dirs[0] / "nested-dir.lock/sub/data")
    preserved.append(nested)

    # Run twice to verify that cleanup is idempotent.
    for _ in range(2):
        _run_android_lock_cleanup(tmp_path)
        for path in removed:
            assert not path.exists() and not path.is_symlink(), path
        assert not (dirs[0] / "directory.lock").exists()
        for path in preserved:
            assert path.is_file(), path
        assert dirs[0].joinpath("userdata-qemu.img").read_text() == "keep"


def test_android_startup_lock_cleanup_allows_first_start(tmp_path: Path) -> None:
    _run_android_lock_cleanup(tmp_path)
    assert list((tmp_path / "android-home").iterdir()) == []


def test_tailscale_novnc_waits_for_tailscale_and_resyncs_after_publish() -> None:
    script = NOVNC_SCRIPT.read_text()
    assert "function Wait-TailscaleReady" in script
    assert "HARPY_TAILSCALE_WAIT_SECONDS" in script
    assert "HARPY_TAILSCALE_POLL_SECONDS" in script
    assert "$dns = Wait-TailscaleReady -Log $Log" in script
    assert "function Update-AndroidNoVncAfterPublish" in script
    assert '"--no-deps", "hermes"' in script
    for name in ("run-harpy.ps1", "start-stack.ps1"):
        text = (WINDOWS_DIR / name).read_text()
        assert "Update-AndroidNoVncAfterPublish -EnvFile $envFile" in text, name
