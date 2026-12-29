"""Tests for Fix 1: install .env must be authoritative over host env vars."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE_ENV_SCRIPT = REPO_ROOT / "scripts" / "windows" / "compose-env.ps1"

COMPOSE_LAUNCHERS = [
    REPO_ROOT / "scripts" / "windows" / "harpy-cli.ps1",
    REPO_ROOT / "scripts" / "windows" / "run-harpy.ps1",
    REPO_ROOT / "scripts" / "windows" / "start-stack.ps1",
    REPO_ROOT / "scripts" / "windows" / "rollback.ps1",
    REPO_ROOT / "scripts" / "windows" / "tailscale-novnc.ps1",
    REPO_ROOT / "scripts" / "host" / "power_watcher.ps1",
]


def test_compose_env_helper_defines_expected_functions_and_guards():
    assert COMPOSE_ENV_SCRIPT.is_file()
    content = COMPOSE_ENV_SCRIPT.read_text(encoding="utf-8")
    assert "function Get-DotEnvKeys" in content
    assert "function Invoke-WithAuthoritativeDotEnv" in content
    assert "$PreserveKeys" in content
    assert "ProtectedHostEnvKeys" in content
    assert '"PATH"' in content
    assert "finally {" in content


@pytest.mark.parametrize("launcher", COMPOSE_LAUNCHERS, ids=lambda p: p.name)
def test_every_compose_launcher_uses_authoritative_dotenv(launcher: Path):
    content = launcher.read_text(encoding="utf-8")
    assert "compose-env.ps1" in content
    assert "Invoke-WithAuthoritativeDotEnv" in content


def test_docker_compose_preserves_per_service_secret_isolation():
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    # Adding env_file: .env to services would leak Telegram/AWS secrets into
    # hermes and LLM keys into worker, while still not overriding ${VAR}
    # interpolation. Keep explicit per-service environment allowlists.
    assert "env_file:" not in compose


def test_release_workflow_bundles_compose_env_helper():
    release = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )
    assert "scripts/windows" in release


def test_powershell_invoke_with_authoritative_dotenv_strips_and_restores(tmp_path: Path):
    ps = shutil.which("pwsh") or shutil.which("powershell")
    if not ps:
        pytest.skip("PowerShell not available on this host")

    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\n"
        "DEEPSEEK_API_KEY=valid-from-dotenv\n"
        "XAI_API_KEY=\n"
        "export HARPY_VERSION=v2.9.0\n"
        "CLI_OWN_VAR=from-dotenv\n",
        encoding="utf-8",
    )
    probe = (
        f". '{COMPOSE_ENV_SCRIPT}'; "
        "$env:DEEPSEEK_API_KEY = 'stale-host-key'; "
        "$env:XAI_API_KEY = 'stale-xai-key'; "
        "$env:HARPY_VERSION = 'stale-ver'; "
        "$env:CLI_OWN_VAR = 'cli-intentional'; "
        "$env:UNRELATED_HOST_VAR = 'keep-unrelated'; "
        "$inside = Invoke-WithAuthoritativeDotEnv "
        f"-EnvFile '{env_file}' -PreserveKeys @('CLI_OWN_VAR') -ScriptBlock {{ "
        "  @($env:DEEPSEEK_API_KEY, $env:XAI_API_KEY, $env:HARPY_VERSION, $env:CLI_OWN_VAR, $env:UNRELATED_HOST_VAR) -join '|' "
        "}; "
        "$after = @($env:DEEPSEEK_API_KEY, $env:XAI_API_KEY, $env:HARPY_VERSION, $env:CLI_OWN_VAR) -join '|'; "
        'Write-Output "INSIDE=$inside"; '
        'Write-Output "AFTER=$after"'
    )
    proc = subprocess.run(
        [ps, "-NoProfile", "-Command", probe],
        capture_output=True,
        text=True,
        check=True,
    )
    lines = dict(
        line.split("=", 1) for line in proc.stdout.strip().splitlines() if "=" in line
    )
    assert lines["INSIDE"] == "|||cli-intentional|keep-unrelated"
    assert lines["AFTER"] == "stale-host-key|stale-xai-key|stale-ver|cli-intentional"
