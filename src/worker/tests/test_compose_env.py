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


def test_launchers_fail_closed_when_compose_env_helper_is_missing():
    # A missing helper must not silently fall back to running docker compose
    # with host env vars taking precedence over the install .env.
    silent_fallbacks = (
        "} else {\n        & $invoke",
        "return & $invoke",
        "} else {\n            Invoke-NoVncDocker -Arguments $composeArgs",
        "$output = & docker @arguments",
    )
    for launcher in COMPOSE_LAUNCHERS:
        content = launcher.read_text(encoding="utf-8")
        assert "refusing to run docker compose" in content, launcher.name
        for pattern in silent_fallbacks:
            assert pattern not in content, (launcher.name, pattern)


def _write_staging(staging: Path, launchers: dict[str, str], include_helper: bool) -> None:
    for relative in (
        "docker-compose.yml",
        "Caddyfile",
        ".env.example",
        "run-harpy.ps1",
        "install.ps1",
        "harpy.cmd",
        "harpy.ps1",
    ):
        (staging / relative).write_text("# stub\n", encoding="utf-8")
    (staging / "scripts" / "windows").mkdir(parents=True)
    for name, content in launchers.items():
        (staging / "scripts" / "windows" / name).write_text(content, encoding="utf-8")
    if include_helper:
        (staging / "scripts" / "windows" / "compose-env.ps1").write_text(
            COMPOSE_ENV_SCRIPT.read_text(encoding="utf-8"), encoding="utf-8"
        )


def _run_bundle_staging_check(staging: Path) -> subprocess.CompletedProcess:
    ps = shutil.which("pwsh") or shutil.which("powershell")
    command = (
        f". '{REPO_ROOT / 'install.ps1'}'; "
        f"try {{ Test-BundleStaging -StagingDir '{staging}'; 'STAGING_OK' }} "
        "catch { 'STAGING_REJECTED: ' + $_.Exception.Message }"
    )
    return subprocess.run(
        [ps, "-NoProfile", "-Command", command],
        capture_output=True,
        text=True,
        check=True,
    )


def test_installer_requires_compose_env_helper_only_when_launchers_use_it(tmp_path: Path):
    ps = shutil.which("pwsh") or shutil.which("powershell")
    if not ps:
        pytest.skip("PowerShell not available on this host")

    legacy = {
        "run-harpy.ps1": "docker compose up -d\n",
        "harpy-cli.ps1": "& docker compose ps\n",
    }
    current = {
        "run-harpy.ps1": (REPO_ROOT / "scripts" / "windows" / "run-harpy.ps1").read_text(encoding="utf-8"),
        "harpy-cli.ps1": (REPO_ROOT / "scripts" / "windows" / "harpy-cli.ps1").read_text(encoding="utf-8"),
    }

    # Older release without the helper and without references to it: accepted.
    old_bundle = tmp_path / "old"
    old_bundle.mkdir()
    _write_staging(old_bundle, legacy, include_helper=False)
    assert "STAGING_OK" in _run_bundle_staging_check(old_bundle).stdout

    # Bundle whose launchers use the helper but do not ship it: rejected.
    broken_bundle = tmp_path / "broken"
    broken_bundle.mkdir()
    _write_staging(broken_bundle, current, include_helper=False)
    rejected = _run_bundle_staging_check(broken_bundle).stdout
    assert "STAGING_REJECTED" in rejected
    assert "compose-env.ps1" in rejected

    # Current bundle shipping the helper: accepted.
    good_bundle = tmp_path / "good"
    good_bundle.mkdir()
    _write_staging(good_bundle, current, include_helper=True)
    assert "STAGING_OK" in _run_bundle_staging_check(good_bundle).stdout


def test_powershell_dotenv_key_parsing_handles_export_indent_and_bom(tmp_path: Path):
    ps = shutil.which("pwsh") or shutil.which("powershell")
    if not ps:
        pytest.skip("PowerShell not available on this host")

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\ufeff# comment\n"
        "  INDENTED_KEY=1\n"
        "export EXPORTED_KEY=2\n"
        "\texport TAB_EXPORTED_KEY=3\n"
        "SPACED_EQUALS = 4\n"
        "PLAIN_KEY=5\n",
        encoding="utf-8",
    )
    probe = (
        f". '{COMPOSE_ENV_SCRIPT}'; "
        f"(Get-DotEnvKeys -Path '{env_file}') -join '|'"
    )
    proc = subprocess.run(
        [ps, "-NoProfile", "-Command", probe],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "INDENTED_KEY|EXPORTED_KEY|TAB_EXPORTED_KEY|SPACED_EQUALS|PLAIN_KEY"
