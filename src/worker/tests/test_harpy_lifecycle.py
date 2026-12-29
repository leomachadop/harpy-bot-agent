"""Behavioral and static checks for harpy pause, harpy resume and harpy reset."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import stat
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
HARPY_CLI = REPO_ROOT / "scripts" / "windows" / "harpy-cli.ps1"


def _powershell_executable() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


def _run_powershell(exe, args, *, env=None, cwd=None):
    command = [exe, "-NoProfile", "-NonInteractive"]
    if os.name == "nt":
        command += ["-ExecutionPolicy", "Bypass"]
    command += args
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        env=env,
        cwd=str(cwd) if cwd is not None else None,
        timeout=90,
    )

LIFECYCLE = REPO_ROOT / "scripts" / "windows" / "harpy-lifecycle.ps1"

# name|state|project|service
DEFAULT_CONTAINERS = [
    "harpy-hermes|running|harpy-bot-agent|hermes",
    "harpy-worker|running|harpy-bot-agent|worker",
    "harpy-docker-proxy|running|harpy-bot-agent|docker-proxy",
    "harpy-hermes-dashboard|running|harpy-bot-agent|hermes-dashboard",
    "harpy-caddy|running|harpy-bot-agent|caddy",
    "harpy-watchtower|running|harpy-bot-agent|watchtower",
    "harpy-android|running|harpy-bot-agent|android",
    "harpy-tailscale|running|tailscale|tailscale",
    "harpy-whatsapp|running|whatsapp-primary|whatsapp",
    "harpy-browser|exited|browser|browser",
    "unrelated-db|running|other|db",
]
ADDON_NETWORK = ["harpy-android", "harpy-hermes", "harpy-worker", "harpy-tailscale", "harpy-whatsapp", "harpy-browser"]
MOUNTS = {
    "harpy-hermes": "harpy_hermes_data harpy_adb_keys ",
    "harpy-hermes-dashboard": "harpy_hermes_data ",
    "harpy-worker": "harpy_hermes_data ",
    "harpy-caddy": "harpy_caddy_data harpy_caddy_config ",
    "harpy-android": "harpy_android_avd_data ",
    "harpy-docker-proxy": "",
    "harpy-watchtower": "",
}
VOLUMES = [
    "harpy_hermes_data",
    "harpy_adb_keys",
    "harpy_caddy_data",
    "harpy_caddy_config",
    "harpy_android_avd_data",
]

FAKE_DOCKER = r'''#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
state_dir = os.environ["FAKE_STATE"]
with open(os.path.join(state_dir, "calls.log"), "a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\n")

def lines(name):
    path = os.path.join(state_dir, name)
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [l.rstrip("\n") for l in fh if l.strip()]

if args[:1] == ["ps"]:
    if "network=harpy_addons" in args:
        print("\n".join(lines("addons.txt")))
    else:
        print("\n".join(lines("containers.txt")))
    sys.exit(0)
if args[:2] == ["volume", "inspect"]:
    sys.exit(0 if args[2] in lines("volumes.txt") else 1)
if args[:1] == ["inspect"]:
    fmt = args[2]
    name = args[3]
    if ".Mounts" in fmt:
        mounts = dict(l.split("=", 1) for l in lines("mounts.txt"))
        print(mounts.get(name, ""))
    else:
        print("example/" + name + ":test")
    sys.exit(0)
if args[:1] == ["run"]:
    if os.environ.get("FAKE_BACKUP_FAIL") == "1":
        sys.exit(1)
    host_dir = None
    for i, a in enumerate(args):
        if a == "--mount" and args[i + 1].endswith(",target=/backup"):
            host_dir = args[i + 1][len("type=bind,source="):-len(",target=/backup")]
    archive = args[args.index("-czf") + 1].split("/")[-1]
    os.makedirs(host_dir, exist_ok=True)
    with open(os.path.join(host_dir, archive), "wb") as fh:
        fh.write(b"fake-backup")
    sys.exit(0)
sys.exit(0)
'''


def _setup(tmp_path: Path):
    install = tmp_path / "install"
    (install / "scripts" / "windows").mkdir(parents=True)
    shutil.copyfile(HARPY_CLI, install / "scripts" / "windows" / "harpy-cli.ps1")
    shutil.copyfile(LIFECYCLE, install / "scripts" / "windows" / "harpy-lifecycle.ps1")
    shutil.copyfile(HARPY_CLI.parent / "compose-env.ps1", install / "scripts" / "windows" / "compose-env.ps1")
    (install / "docker-compose.yml").write_text("name: harpy-bot-agent\n", encoding="utf-8")
    (install / ".env").write_text("LOCAL_DASHBOARD_HOST=harpy.localhost\n", encoding="utf-8")
    state = tmp_path / "fake"
    state.mkdir()
    (state / "containers.txt").write_text("\n".join(DEFAULT_CONTAINERS) + "\n", encoding="utf-8")
    (state / "addons.txt").write_text("\n".join(ADDON_NETWORK) + "\n", encoding="utf-8")
    (state / "mounts.txt").write_text("".join(f"{k}={v}\n" for k, v in MOUNTS.items()), encoding="utf-8")
    (state / "volumes.txt").write_text("\n".join(VOLUMES) + "\n", encoding="utf-8")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(FAKE_DOCKER, encoding="utf-8")
    docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
    env = dict(os.environ)
    env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
    env["FAKE_STATE"] = str(state)
    return install, state, env


def _cli(install: Path, env: dict, *args: str):
    exe = _powershell_executable()
    return _run_powershell(exe, ["-File", str(install / "scripts" / "windows" / "harpy-cli.ps1"), *args], env=env)


def _calls(state: Path) -> list[str]:
    log = state / "calls.log"
    if not log.exists():
        return []
    return [line.strip() for line in log.read_text(encoding="utf-8").splitlines()]


def _mutations(state: Path) -> list[str]:
    out = []
    for c in _calls(state):
        words = c.split(" ")
        if words[0] in {"stop", "start", "run"} or c.startswith("volume rm"):
            out.append(c)
        elif words[0] == "compose" and any(w in {"stop", "rm", "up", "start", "down"} for w in words):
            out.append(c)
    return out


needs_pwsh = pytest.mark.skipif(
    _powershell_executable() is None or os.name == "nt",
    reason="needs pwsh on a POSIX host for the python fake docker",
)


def test_lifecycle_script_is_part_of_cli_and_documents_commands():
    cli = HARPY_CLI.read_text(encoding="utf-8")
    lifecycle = LIFECYCLE.read_text(encoding="utf-8")
    assert "harpy-lifecycle.ps1" in cli
    for command in ("pause", "resume", "reset"):
        assert f'"{command}"' in cli
    assert "function Invoke-Pause" in lifecycle
    assert "function Invoke-Resume" in lifecycle
    assert "function Invoke-Reset" in lifecycle
    assert "Confirm-Reset" in lifecycle
    assert "--volumes" not in lifecycle
    assert '"down"' not in lifecycle


@needs_pwsh
def test_pause_stops_only_non_essential_and_resume_restores(tmp_path):
    install, state, env = _setup(tmp_path)

    dry = _cli(install, env, "pause", "--dry-run")
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "Would stop: harpy-android, harpy-tailscale, harpy-whatsapp" in dry.stdout
    assert _mutations(state) == []
    assert not (install / "state" / "pause-state.json").exists()

    paused = _cli(install, env, "pause")
    assert paused.returncode == 0, paused.stdout + paused.stderr
    assert _mutations(state) == ["stop harpy-android", "stop harpy-tailscale", "stop harpy-whatsapp"]
    saved = json.loads((install / "state" / "pause-state.json").read_text(encoding="utf-8"))
    assert saved["stopped"] == ["harpy-android", "harpy-tailscale", "harpy-whatsapp"]

    status = _cli(install, env, "pause", "status")
    assert status.returncode == 0
    assert "Stopped containers: harpy-android, harpy-tailscale, harpy-whatsapp" in status.stdout

    resumed = _cli(install, env, "resume")
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert _mutations(state)[3:] == ["start harpy-android", "start harpy-tailscale", "start harpy-whatsapp"]
    assert not (install / "state" / "pause-state.json").exists()

    again = _cli(install, env, "resume")
    assert again.returncode == 0
    assert "not paused" in again.stdout


@needs_pwsh
def test_pause_keep_option_and_env_default(tmp_path):
    install, state, env = _setup(tmp_path)
    kept = _cli(install, env, "pause", "--keep", "whatsapp")
    assert kept.returncode == 0, kept.stdout + kept.stderr
    assert _mutations(state) == ["stop harpy-android", "stop harpy-tailscale"]
    assert "Kept by request: harpy-whatsapp" in kept.stdout

    install2, state2, env2 = _setup(tmp_path / "second")
    with open(install2 / ".env", "a", encoding="utf-8") as fh:
        fh.write("HARPY_PAUSE_KEEP=android,tailscale\n")
    kept_env = _cli(install2, env2, "pause")
    assert kept_env.returncode == 0, kept_env.stdout + kept_env.stderr
    assert _mutations(state2) == ["stop harpy-whatsapp"]


@needs_pwsh
def test_pause_rejects_unknown_options(tmp_path):
    install, state, env = _setup(tmp_path)
    bad = _cli(install, env, "pause", "--all")
    assert bad.returncode == 2
    missing = _cli(install, env, "pause", "--keep")
    assert missing.returncode == 2
    assert _mutations(state) == []


@needs_pwsh
def test_reset_requires_confirmation_and_never_deletes_without_it(tmp_path):
    install, state, env = _setup(tmp_path)

    unconfirmed = _cli(install, env, "reset", "android")
    assert unconfirmed.returncode == 3, unconfirmed.stdout + unconfirmed.stderr
    assert "needs explicit confirmation" in unconfirmed.stderr
    assert _mutations(state) == []

    wrong = _cli(install, env, "reset", "android", "--confirm", "hermes")
    assert wrong.returncode == 3
    assert _mutations(state) == []

    dry = _cli(install, env, "reset", "android", "--dry-run")
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "Volumes to recreate: harpy_android_avd_data" in dry.stdout
    assert _mutations(state) == []

    unknown = _cli(install, env, "reset", "worker", "--confirm", "worker")
    assert unknown.returncode == 2
    assert _mutations(state) == []


@needs_pwsh
def test_reset_android_with_backup_recreates_only_its_volume(tmp_path):
    install, state, env = _setup(tmp_path)
    result = _cli(install, env, "reset", "android", "--backup", "--confirm", "android")
    assert result.returncode == 0, result.stdout + result.stderr
    muts = _mutations(state)
    assert muts[0].endswith(" stop android"), muts
    runs = [m for m in muts if m.startswith("run ")]
    assert len(runs) == 1 and "harpy_android_avd_data:/volume:ro" in runs[0]
    assert muts.index(runs[0]) < muts.index("volume rm harpy_android_avd_data")
    assert [m for m in muts if m.startswith("volume rm")] == ["volume rm harpy_android_avd_data"]
    assert muts[-1].endswith(" up -d android"), muts
    assert not any(" down" in m for m in muts)
    backups = list((install / "backups" / "volumes").glob("*-android/harpy_android_avd_data.tar.gz"))
    assert len(backups) == 1
    assert "Reset complete: android" in result.stdout


@needs_pwsh
def test_reset_hermes_stops_every_container_mounting_its_volumes(tmp_path):
    install, state, env = _setup(tmp_path)
    result = _cli(install, env, "reset", "hermes", "--confirm=hermes")
    assert result.returncode == 0, result.stdout + result.stderr
    muts = _mutations(state)
    stop = next(m for m in muts if " stop " in f" {m} ")
    for svc in ("hermes", "hermes-dashboard", "worker"):
        assert svc in stop.split(), stop
    assert sorted(m for m in muts if m.startswith("volume rm")) == [
        "volume rm harpy_adb_keys",
        "volume rm harpy_hermes_data",
    ]
    assert not any(m.startswith("run ") for m in muts)


@needs_pwsh
def test_reset_backup_failure_aborts_before_deleting(tmp_path):
    install, state, env = _setup(tmp_path)
    env["FAKE_BACKUP_FAIL"] = "1"
    result = _cli(install, env, "reset", "android", "--backup", "--confirm", "android")
    assert result.returncode == 1
    muts = _mutations(state)
    assert not any(m.startswith("volume rm") for m in muts)
    assert not any(" rm " in f" {m} " for m in muts)
    assert any(m.endswith(" start android") for m in muts), muts
