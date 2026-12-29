"""Regression checks for zero-friction Windows setup, volumes and public-image hygiene."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE = REPO_ROOT / "docker-compose.yml"
DOCKERIGNORE = REPO_ROOT / ".dockerignore"
HERMES_DOCKERIGNORE = REPO_ROOT / "docker" / "hermes" / ".dockerignore"
WORKER_DOCKERFILE = REPO_ROOT / "docker" / "worker" / "Dockerfile"
HERMES_DOCKERFILE = REPO_ROOT / "docker" / "hermes" / "Dockerfile"
WINDOWS_SCRIPTS = REPO_ROOT / "scripts" / "windows"
RUN_HARPY = WINDOWS_SCRIPTS / "run-harpy.ps1"
ROOT_RUN_HARPY = REPO_ROOT / "run-harpy.ps1"
ROOT_INSTALL = REPO_ROOT / "install.ps1"
ROOT_HARPY_PS1 = REPO_ROOT / "harpy.ps1"
ROOT_HARPY_CMD = REPO_ROOT / "harpy.cmd"
SCRIPT_INSTALL = WINDOWS_SCRIPTS / "install.ps1"
HARPY_CLI = WINDOWS_SCRIPTS / "harpy-cli.ps1"
README = REPO_ROOT / "README.md"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _powershell_executable() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


def _run_powershell(
    exe: str,
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
):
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


# ── Persistent volume protection ─────────────────────────────────────────────


def test_hermes_volume_is_pinned_with_explicit_name():
    compose = _read(COMPOSE)
    volumes_section = compose[compose.index("\nvolumes:\n") + 1:]

    assert re.search(r"^  hermes_data:\n    name: harpy_hermes_data\s*$", volumes_section, re.M)
    # Both Hermes containers mount the named volume read-write at /opt/data;
    # the worker mounts it read-only to deliver Hermes-generated media.
    mounts = re.findall(r"^\s*- (hermes_data:/opt/data(?::ro)?)\s*$", compose, re.M)
    assert mounts == [
        "hermes_data:/opt/data",
        "hermes_data:/opt/data",
        "hermes_data:/opt/data:ro",
    ]


def test_no_windows_script_ever_removes_docker_volumes():
    scripts = sorted(WINDOWS_SCRIPTS.glob("*.ps1"))
    assert scripts, "expected scripts under scripts/windows"
    # The root-level entrypoints/wrappers must keep the same guarantees.
    for extra in (ROOT_RUN_HARPY, ROOT_INSTALL, ROOT_HARPY_PS1):
        assert extra.is_file()
        scripts.append(extra)

    forbidden = [
        re.compile(r"\bdown\b[^\r\n]*(?:-v\b|--volumes\b)", re.I),
        re.compile(r"--volumes\b", re.I),
        re.compile(r"\bvolume\s+(?:rm|remove|prune)\b", re.I),
        re.compile(r"docker\s+system\s+prune\b[^\r\n]*--volumes", re.I),
        re.compile(r"Remove-Item[^\r\n]*\bvolume\b", re.I),
    ]

    for script in scripts:
        text = _read(script)
        for pattern in forbidden:
            assert not pattern.search(text), f"{script.name} matches forbidden pattern {pattern.pattern}"

    cmd_shim = _read(ROOT_HARPY_CMD)
    for pattern in forbidden:
        assert not pattern.search(cmd_shim), f"harpy.cmd matches forbidden pattern {pattern.pattern}"


# ── Public image hygiene ─────────────────────────────────────────────────────


def _active_dockerignore_lines(path: Path) -> list[str]:
    return [
        line.strip()
        for line in _read(path).splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def test_root_dockerignore_allowlists_only_worker_runtime_files():
    patterns = _active_dockerignore_lines(DOCKERIGNORE)

    assert patterns[0] == "*"
    assert {line for line in patterns if line.startswith("!")} == {
        "!requirements.txt",
        "!src/",
        "!src/worker/",
        "!src/worker/**",
    }
    for expected in (
        ".env",
        ".env.*",
        "**/.env",
        "**/.env.*",
        "*.env",
        "docker-config.json",
        "state/",
        "logs/",
        "*.log",
        ".git/",
        ".github/",
        ".venv/",
        "venv/",
        "src/worker/tests/",
        "**/__pycache__/",
        "**/*.py[cod]",
        ".pytest_cache/",
        ".coverage",
        "htmlcov/",
    ):
        assert expected in patterns, expected


def test_hermes_dockerignore_allowlists_only_seeder_hook_and_templates():
    patterns = _active_dockerignore_lines(HERMES_DOCKERIGNORE)

    assert patterns[0] == "*"
    assert {line for line in patterns if line.startswith("!")} == {
        "!Dockerfile",
        "!50-harpy-profiles",
        "!seed.py",
        "!templates/",
        "!templates/**",
        "!skills/",
        "!skills/**",
    }
    for expected in (
        ".env",
        ".env.*",
        "**/.env",
        "**/.env.*",
        "*.env",
        "docker-config.json",
        "state/",
        "logs/",
        "*.log",
        ".git/",
        "__pycache__/",
        "**/__pycache__/",
        "**/*.py[cod]",
    ):
        assert expected in patterns, expected


def _dockerfile_copy_sources(dockerfile: Path) -> list[str]:
    sources: list[str] = []
    for line in _read(dockerfile).splitlines():
        stripped = line.strip()
        if stripped.startswith(("COPY ", "ADD ")):
            assert not stripped.startswith("ADD "), f"ADD is not allowed: {stripped}"
            args = [part for part in stripped.split()[1:] if not part.startswith("--")]
            assert len(args) >= 2, f"unexpected COPY line: {stripped}"
            sources.extend(args[:-1])
    return sources


def test_dockerfiles_only_copy_expected_runtime_files_and_no_secrets():
    assert _dockerfile_copy_sources(WORKER_DOCKERFILE) == ["requirements.txt", "src/worker"]
    assert _dockerfile_copy_sources(HERMES_DOCKERFILE) == [
        "seed.py",
        "templates/",
        "skills/",
        "50-harpy-profiles",
    ]

    for dockerfile in (WORKER_DOCKERFILE, HERMES_DOCKERFILE):
        text = _read(dockerfile)
        assert "COPY . " not in text
        assert "COPY ./" not in text
        for sensitive in (".env", "state/", "logs/", "tests", "docker-config"):
            for line in text.splitlines():
                if line.strip().startswith(("COPY ", "ADD ")):
                    assert sensitive not in line, f"{dockerfile.name} copies {sensitive}"
        for line in text.splitlines():
            if line.strip().upper().startswith("ENV "):
                assert not re.search(
                    r"(SECRET|TOKEN|PASSWORD|API_KEY|OPENROUTER|TELEGRAM|AWS_)", line, re.I
                ), f"{dockerfile.name} embeds a secret-like ENV: {line}"


def test_dockerfile_and_workflows_use_current_python_and_pinned_dependencies():
    worker_dockerfile = _read(WORKER_DOCKERFILE)
    assert worker_dockerfile.splitlines()[0].strip() == "FROM python:3.14-slim"

    requirements = _read(REPO_ROOT / "requirements.txt")
    assert "boto3>=1.45,<2" in requirements
    assert "httpx>=0.29,<1" in requirements
    assert "markitdown[pdf,docx,xlsx,xls,pptx]==0.1.10" in requirements
    dev_requirements = _read(REPO_ROOT / "requirements-dev.txt")
    assert "pytest>=9,<10" in dev_requirements

    for workflow_path in (CI_WORKFLOW, RELEASE_WORKFLOW):
        workflow = _read(workflow_path)
        assert 'python-version: "3.14"' in workflow
        assert 'python-version: "3.15"' not in workflow


# ── Windows runner (run-harpy.ps1) ───────────────────────────────────────────


def test_run_harpy_script_has_required_features():
    script = _read(RUN_HARPY)

    # 1. Docker Desktop check / start / wait.
    assert "Docker Desktop.exe" in script
    assert "Start-Process" in script
    assert "Test-DockerReady" in script
    assert '-FilePath "docker" -Arguments @("info")' in script
    assert "DockerWaitSeconds" in script

    # 2. Idempotent .env management.
    assert "Copy-Item" in script
    assert ".env.example" in script
    assert "Appending new variable from .env.example" in script
    assert "AppendAllText" in script
    assert "HERMES_DASHBOARD_BASIC_AUTH_SECRET" in script
    assert "RandomNumberGenerator" in script
    assert "No containers were started" in script
    for key in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "SQS_QUEUE_URL",
        "TELEGRAM_BOT_TOKEN",
        "DEEPSEEK_API_KEY",
        "LLM_MODEL",
        "HERMES_DEFAULT_API_KEY",
        "HERMES_ADMIN_API_KEY",
        "HERMES_GUEST_API_KEY",
        "HERMES_CASA_API_KEY",
        "HERMES_PARTNER_API_KEY",
        "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD",
    ):
        assert key in script
    # Legacy OpenRouter .env files stay documented/supported.
    assert "OPENROUTER_API_KEY" in script
    assert "Required variables in .env are still empty or placeholder" in script

    # 3. Safe start/update: pull + up -d --remove-orphans, no local build.
    assert "@(\"pull\")" in script
    assert '@("up", "-d", "--remove-orphans")' in script
    assert "--build" not in script
    # Host data directories are created when missing and never deleted.
    assert "Initialize-HostDataDirectories" in script
    assert '@("state", "workspaces", "addons", "power")' in script

    # 4. Idempotent Task Scheduler setup with -SkipTasks.
    assert "$SkipTasks" in script
    assert "register-tasks.ps1" in script
    assert "-StackTrigger Startup" in script
    assert "-PowerWatcherTrigger Startup" in script
    assert "Registered or updated HarpyBotAgent-Stack and HarpyBotAgent-PowerWatcher" in script

    # 5. Status summary.
    assert "Invoke-NativeCommand" in script
    assert "PSNativeCommandUseErrorActionPreference" in script
    assert '"ps"' in script
    assert "Dashboard URL: http://" in script
    assert "LOCAL_DASHBOARD_HOST" in script


def test_register_tasks_registers_resilient_power_watcher():
    script = _read(WINDOWS_SCRIPTS / "register-tasks.ps1")

    assert 'HarpyBotAgent-PowerWatcher' in script
    assert '"host"' in script
    assert '"power_watcher.ps1"' in script

    # Power watcher settings: unlimited runtime, restart on failure, battery
    # restrictions disabled, and a repetition safeguard for silent exit-0 runs.
    assert "-ExecutionTimeLimit ([TimeSpan]::Zero)" in script
    assert "-RestartCount 3" in script
    assert "-RestartInterval (New-TimeSpan -Minutes 1)" in script
    assert "-AllowStartIfOnBatteries" in script
    assert "-DontStopIfGoingOnBatteries" in script
    assert "-MultipleInstances IgnoreNew" in script
    assert "-RepetitionInterval (New-TimeSpan -Minutes 5)" in script
    # Default trigger: boot without login as SYSTEM (no interactive console
    # window that Windows Terminal could host and close).
    assert '[string]$PowerWatcherTrigger = "Startup"' in script
    assert 'New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest' in script

    unregister = _read(WINDOWS_SCRIPTS / "unregister-tasks.ps1")
    assert "HarpyBotAgent-Stack" in unregister
    assert "HarpyBotAgent-PowerWatcher" in unregister


def test_power_shutdown_uses_only_pcoff_pccancel_and_power_watcher():
    compose = _read(COMPOSE)
    hermes_block = compose[compose.index("\n  hermes:\n"): compose.index("\n  docker-proxy:\n")]
    assert "./state:/state" not in hermes_block
    assert "./workspaces:/workspaces" in hermes_block
    assert "./addons:/addons" in hermes_block
    # The worker still owns ./state for activity heartbeat and session state.
    assert compose.count("- ./state:/state") == 1

    admin_soul = _read(REPO_ROOT / "docker" / "hermes" / "templates" / "admin" / "SOUL.md")
    assert "/pcoff" in admin_soul
    assert "/pccancel" in admin_soul
    assert "Never create shutdown files or signals" in admin_soul

    admin_config = _read(REPO_ROOT / "docker" / "hermes" / "templates" / "admin" / "config.yaml")
    assert "/state" not in admin_config


def test_root_run_harpy_wrapper_forwards_to_scripts_windows_runner():
    assert ROOT_RUN_HARPY.is_file()
    wrapper = _read(ROOT_RUN_HARPY)

    assert 'Join-Path' in wrapper
    assert '"scripts"' in wrapper
    assert '"windows"' in wrapper
    assert '"run-harpy.ps1"' in wrapper
    for parameter in ("$RepoRoot", "$DockerWaitSeconds", "$PollSeconds", "$SkipTasks", "$LogFile"):
        assert parameter in wrapper
    assert "& $runner @PSBoundParameters" in wrapper
    assert "exit $LASTEXITCODE" in wrapper


def test_run_harpy_powershell_syntax_is_valid():
    shells = _available_powershells()
    if not shells:
        pytest.skip("PowerShell is not installed")

    command = (
        "$tokens = $null; $errors = $null; "
        "[System.Management.Automation.Language.Parser]::ParseFile($env:HARPY_PS_FILE, [ref]$tokens, [ref]$errors) | Out-Null; "
        "if ($errors -and $errors.Count -gt 0) { $errors | ForEach-Object { Write-Output $_.Message }; exit 1 }"
    )
    scripts = sorted(WINDOWS_SCRIPTS.glob("*.ps1")) + [
        ROOT_RUN_HARPY,
        ROOT_INSTALL,
        ROOT_HARPY_PS1,
    ]
    for shell_name, exe in shells:
        for script in scripts:
            env = dict(os.environ, HARPY_PS_FILE=str(script))
            result = _run_powershell(exe, ["-Command", command], env=env)
            assert result.returncode == 0, f"{shell_name} {script.name}: {result.stdout}{result.stderr}"


def _install_fake_docker(bin_dir: Path) -> None:
    if os.name == "nt":
        content = (
            b"@echo off\r\n"
            b"if \"%1\"==\"info\" exit /b 0\r\n"
            b"echo FAKE-DOCKER %* >>\"%HARPY_FAKE_DOCKER_LOG%\"\r\n"
            b"exit /b 0\r\n"
        )
        (bin_dir / "docker.cmd").write_bytes(content)
    else:
        content = (
            "#!/bin/sh\n"
            "if [ \"$1\" = \"info\" ]; then exit 0; fi\n"
            "printf 'FAKE-DOCKER %s\\n' \"$*\" >> \"$HARPY_FAKE_DOCKER_LOG\"\n"
            "exit 0\n"
        )
        path = bin_dir / "docker"
        path.write_text(content, encoding="ascii")
        path.chmod(0o755)


def _run_harpy(repo: Path, fake_bin: Path, docker_log: Path, *extra: str):
    exe = _powershell_executable()
    assert exe is not None
    env = dict(os.environ)
    env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
    env["HARPY_FAKE_DOCKER_LOG"] = str(docker_log)
    return _run_powershell(
        exe,
        ["-File", str(RUN_HARPY), "-RepoRoot", str(repo), "-SkipTasks", *extra],
        env=env,
    )


def _setup_runner_repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copyfile(COMPOSE, repo / "docker-compose.yml")
    shutil.copyfile(REPO_ROOT / ".env.example", repo / ".env.example")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _install_fake_docker(fake_bin)
    docker_log = tmp_path / "docker-calls.log"
    return repo, fake_bin, docker_log


def test_run_harpy_first_run_creates_env_lists_required_and_skips_containers(tmp_path):
    if _powershell_executable() is None:
        pytest.skip("PowerShell is not installed")
    repo, fake_bin, docker_log = _setup_runner_repo(tmp_path)

    result = _run_harpy(repo, fake_bin, docker_log)

    assert result.returncode == 0, result.stdout + result.stderr
    env_text = _read(repo / ".env")
    assert "AWS_ACCESS_KEY_ID=replace-with-iam-user-access-key" in env_text
    secret_line = next(
        line for line in env_text.splitlines() if line.startswith("HERMES_DASHBOARD_BASIC_AUTH_SECRET=")
    )
    secret = secret_line.split("=", 1)[1]
    assert re.fullmatch(r"[0-9a-f]{64}", secret)
    assert not docker_log.exists() or docker_log.read_text(encoding="utf-8").strip() == ""

    log = _read(repo / "logs" / "run-harpy.log")
    assert "Created .env from .env.example" in log
    assert "AWS_ACCESS_KEY_ID" in log
    assert "TELEGRAM_BOT_TOKEN" in log
    assert "DEEPSEEK_API_KEY" in log
    assert "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD" in log
    assert "No containers were started" in log


def test_run_harpy_rerun_preserves_env_appends_new_keys_and_updates_stack(tmp_path):
    if _powershell_executable() is None:
        pytest.skip("PowerShell is not installed")
    repo, fake_bin, docker_log = _setup_runner_repo(tmp_path)

    example = _read(repo / ".env.example") + "\nNEW_TEMPLATE_SETTING=demo-value\n"
    (repo / ".env.example").write_text(example, encoding="utf-8")
    (repo / ".env").write_text(
        "AWS_ACCESS_KEY_ID=real-aws-key\n"
        "AWS_SECRET_ACCESS_KEY=real-aws-secret\n"
        "SQS_QUEUE_URL=https://sqs.sa-east-1.amazonaws.com/111122223333/harpy-bot-queue\n"
        "TELEGRAM_BOT_TOKEN=123456:real-token\n"
        "OPENROUTER_API_KEY=sk-or-real-key\n"
        "LLM_MODEL=anthropic/claude-sonnet-5.5\n"
        "HERMES_DEFAULT_API_KEY=default-key-0123456789abcdef\n"
        "HERMES_ADMIN_API_KEY=admin-key-0123456789abcdef\n"
        "HERMES_GUEST_API_KEY=guest-key-0123456789abcdef\n"
        "HERMES_CASA_API_KEY=casa-key-0123456789abcdef\n"
        "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD=strong-password\n"
        "HERMES_DASHBOARD_BASIC_AUTH_SECRET=\n"
        "LOCAL_DASHBOARD_HOST=custom.localhost\n"
        "MY_CUSTOM_VALUE=keep-me",  # deliberately no trailing newline
        encoding="utf-8",
    )

    result = _run_harpy(repo, fake_bin, docker_log)

    assert result.returncode == 0, result.stdout + result.stderr
    env_text = _read(repo / ".env")
    assert "AWS_ACCESS_KEY_ID=real-aws-key" in env_text
    assert "MY_CUSTOM_VALUE=keep-me" in env_text
    # Existing values are preserved verbatim (including legacy OpenRouter config).
    assert "OPENROUTER_API_KEY=sk-or-real-key" in env_text
    assert "LLM_MODEL=anthropic/claude-sonnet-5.5" in env_text
    # Newly introduced multi-provider keys are appended from .env.example.
    assert env_text.count("DEEPSEEK_API_KEY=replace-with-deepseek-api-key") == 1
    assert env_text.count("XAI_API_KEY=") == 1
    assert env_text.count("LLM_FALLBACK_MODEL=grok-4.7") == 1
    assert env_text.count("HERMES_PARTNER_API_KEY=replace-with-a-48-char-hex-secret-partner") == 1
    assert "DEEPSEEK_BASE_URL=https://api.deepseek.com/v1" in env_text
    assert "XAI_BASE_URL=https://api.x.ai/v1" in env_text
    assert env_text.count("NEW_TEMPLATE_SETTING=demo-value") == 1
    assert "MY_CUSTOM_VALUENEW_TEMPLATE_SETTING" not in env_text
    secret_line = next(
        line for line in env_text.splitlines() if line.startswith("HERMES_DASHBOARD_BASIC_AUTH_SECRET=")
    )
    secret = secret_line.split("=", 1)[1]
    assert re.fullmatch(r"[0-9a-f]{64}", secret)

    calls = [line.strip() for line in docker_log.read_text(encoding="utf-8").splitlines() if "harpy-tailscale" not in line]
    assert len(calls) == 3, calls
    assert re.search(r"compose .* pull$", calls[0])
    assert re.search(r"compose .* up -d --remove-orphans$", calls[1])
    assert re.search(r"compose .* ps$", calls[2])
    assert not any(re.search(r"\bdown\b", call) for call in calls)

    log = _read(repo / "logs" / "run-harpy.log")
    assert "Appending new variable from .env.example: DEEPSEEK_API_KEY" in log
    assert "Appending new variable from .env.example: HERMES_PARTNER_API_KEY" in log
    assert "Appending new variable from .env.example: NEW_TEMPLATE_SETTING" in log
    assert "Generated HERMES_DASHBOARD_BASIC_AUTH_SECRET in .env" in log
    assert "DEEPSEEK_API_KEY" in log
    assert "Dashboard URL: http://custom.localhost" in log

    # Host data directories exist and pre-existing contents are preserved.
    for dir_name in ("state", "workspaces", "addons"):
        assert (repo / dir_name).is_dir(), dir_name
    (repo / "workspaces" / "keep.txt").write_text("keep-workspace\n", encoding="utf-8")
    (repo / "addons" / "keep.txt").write_text("keep-addon\n", encoding="utf-8")

    # Re-running is idempotent: the secret and appended keys stay unchanged.
    second = _run_harpy(repo, fake_bin, docker_log)
    assert second.returncode == 0, second.stdout + second.stderr
    env_after = _read(repo / ".env")
    assert env_after == env_text
    assert docker_log.read_text(encoding="utf-8").count("--remove-orphans") == 2
    assert _read(repo / "workspaces" / "keep.txt") == "keep-workspace\n"
    assert _read(repo / "addons" / "keep.txt") == "keep-addon\n"


def test_root_run_harpy_runs_from_bundle_root_and_forwards_parameters(tmp_path):
    if _powershell_executable() is None:
        pytest.skip("PowerShell is not installed")

    bundle = tmp_path / "bundle"
    (bundle / "scripts" / "windows").mkdir(parents=True)
    shutil.copyfile(COMPOSE, bundle / "docker-compose.yml")
    shutil.copyfile(REPO_ROOT / ".env.example", bundle / ".env.example")
    shutil.copyfile(ROOT_RUN_HARPY, bundle / "run-harpy.ps1")
    shutil.copyfile(RUN_HARPY, bundle / "scripts" / "windows" / "run-harpy.ps1")
    shutil.copyfile(WINDOWS_SCRIPTS / "compose-env.ps1", bundle / "scripts" / "windows" / "compose-env.ps1")
    (bundle / ".env").write_text(
        "AWS_ACCESS_KEY_ID=real-aws-key\n"
        "AWS_SECRET_ACCESS_KEY=real-aws-secret\n"
        "SQS_QUEUE_URL=https://sqs.sa-east-1.amazonaws.com/111122223333/harpy-bot-queue\n"
        "TELEGRAM_BOT_TOKEN=123456:real-token\n"
        "OPENROUTER_API_KEY=sk-or-real-key\n"
        "LLM_MODEL=anthropic/claude-sonnet-5.5\n"
        "HERMES_DEFAULT_API_KEY=default-key-0123456789abcdef\n"
        "HERMES_ADMIN_API_KEY=admin-key-0123456789abcdef\n"
        "HERMES_GUEST_API_KEY=guest-key-0123456789abcdef\n"
        "HERMES_CASA_API_KEY=casa-key-0123456789abcdef\n"
        "HERMES_PARTNER_API_KEY=partner-key-0123456789abcdef\n"
        "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD=strong-password\n"
        "HERMES_DASHBOARD_BASIC_AUTH_SECRET=0123456789abcdef0123456789abcdef\n"
        "LOCAL_DASHBOARD_HOST=harpy.localhost\n",
        encoding="utf-8",
    )

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _install_fake_docker(fake_bin)
    docker_log = tmp_path / "docker-calls.log"
    custom_log = tmp_path / "custom-run.log"

    exe = _powershell_executable()
    assert exe is not None
    env = dict(os.environ)
    env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
    env["HARPY_FAKE_DOCKER_LOG"] = str(docker_log)
    result = _run_powershell(
        exe,
        [
            "-File",
            str(bundle / "run-harpy.ps1"),
            "-SkipTasks",
            "-DockerWaitSeconds",
            "42",
            "-PollSeconds",
            "1",
            "-LogFile",
            str(custom_log),
        ],
        env=env,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    calls = [line.strip() for line in docker_log.read_text(encoding="utf-8").splitlines() if "harpy-tailscale" not in line]
    assert len(calls) == 3, calls
    assert re.search(r"compose .* pull$", calls[0])
    assert re.search(r"compose .* up -d --remove-orphans$", calls[1])
    assert re.search(r"compose .* ps$", calls[2])
    assert not any(re.search(r"\bdown\b", call) for call in calls)

    log = _read(custom_log)
    assert f"HarpyBot runner started (RepoRoot={bundle.resolve()})" in log
    assert "Skipping Windows Task Scheduler setup (-SkipTasks)" in log
    assert "Dashboard URL: http://harpy.localhost" in log
    env_text = _read(bundle / ".env")
    assert "AWS_ACCESS_KEY_ID=real-aws-key" in env_text
    assert "LLM_MODEL=anthropic/claude-sonnet-5.5" in env_text


def test_readme_documents_run_harpy_first_run_and_reruns():
    readme = _read(README)

    assert "run-harpy.ps1" in readme
    assert ".\\run-harpy.ps1" in readme
    assert "harpy-bot-windows-vX.Y.Z.zip" in readme
    assert "re-run" in readme.lower() or "rerun" in readme.lower()
    # Global installer/CLI and multi-provider setup are documented.
    assert "irm https://raw.githubusercontent.com/leomachadop/harpy-bot-agent/main/install.ps1 | iex" in readme
    assert "harpy update" in readme
    assert "harpy restart" in readme
    assert "harpy stop" in readme
    assert "harpy status" in readme
    assert "harpy logs" in readme
    assert "DEEPSEEK_API_KEY" in readme
    assert "XAI_API_KEY" in readme
    assert "deepseek-flash" in readme
    assert "grok-4.7" in readme
    assert "partner" in readme
    assert "HERMES_PARTNER_API_KEY" in readme
    assert "workspaces" in readme
    assert "addons" in readme


# ── Windows installer, PATH registration and global harpy CLI ────────────────


def test_install_script_declares_idempotent_installer_and_path_registration():
    script = _read(ROOT_INSTALL)

    for token in (
        "releases/latest",
        "api.github.com/repos/{0}/releases/latest",
        "leomachadop/harpy-bot-agent",
        "harpy-bot-windows-",
        "releases/download",
        "ZipFile]::ExtractToDirectory",
        "USERPROFILE",
        '"harpy-bot"',
        "InstallDir",
        "Version",
        "ZipPath",
        "SkipRun",
        "SkipPathRegistration",
        "Merge-PathValue",
        "SendMessageTimeout",
        "WM_SETTINGCHANGE",
        '"Environment"',
        "Test-ProtectedRelativePath",
        "Get-ReleaseBundle",
        "Copy-BundleToInstallDir",
    ):
        assert token in script, token

    # User-scope PATH registration, deduplicated and broadcast to new terminals.
    assert '[Environment]::SetEnvironmentVariable("Path", $merge.Path, "User")' in script
    assert "$merge.Changed" in script
    assert "$merge.Process" not in script
    assert "0xffff" in script
    # Never overwrite .env or touch state/logs, and never remove Docker volumes.
    assert 'if ($normalized -eq ".env") { return $true }' in script
    assert 'if ($normalized -eq "state" -or $normalized.StartsWith("state\\")) { return $true }' in script
    assert 'if ($normalized -eq "logs" -or $normalized.StartsWith("logs\\")) { return $true }' in script
    assert 'if ($normalized -eq "workspaces" -or $normalized.StartsWith("workspaces\\")) { return $true }' in script
    assert 'if ($normalized -eq "addons" -or $normalized.StartsWith("addons\\")) { return $true }' in script
    for forbidden in (
        "down -v",
        "--volumes",
        "docker volume rm",
        "docker system prune",
        "Remove-Item -LiteralPath $InstallDir",
    ):
        assert forbidden not in script


def test_scripts_windows_install_wrapper_forwards_to_root_installer():
    wrapper = _read(SCRIPT_INSTALL)

    assert "Join-Path" in wrapper
    assert '"install.ps1"' in wrapper
    for parameter in (
        "$InstallDir",
        "$Version",
        "$ZipPath",
        "$SkipRun",
        "$SkipTasks",
        "$SkipPathRegistration",
    ):
        assert parameter in wrapper
    assert "& $installer @PSBoundParameters" in wrapper
    assert "exit $LASTEXITCODE" in wrapper


def test_harpy_shims_and_cli_contract():
    cmd = _read(ROOT_HARPY_CMD)
    ps1 = _read(ROOT_HARPY_PS1)
    cli = _read(HARPY_CLI)

    assert "scripts\\windows\\harpy-cli.ps1" in cmd
    assert "powershell.exe" in cmd
    assert "-ExecutionPolicy Bypass" in cmd
    assert "%*" in cmd
    assert "exit /b %ERRORLEVEL%" in cmd

    assert "scripts" in ps1 and "windows" in ps1 and "harpy-cli.ps1" in ps1
    assert "& $cli @args" in ps1
    assert "exit $LASTEXITCODE" in ps1

    for command in ("start", "update", "restart", "stop", "status", "logs", "help"):
        assert f'"{command}"' in cli
    assert "install.ps1" in cli
    assert "-Version" in cli
    assert "Invoke-DockerCli" in cli
    assert "PSNativeCommandUseErrorActionPreference" in cli
    assert '"up", "-d", "--force-recreate"' in cli
    assert '@("stop")' in cli
    assert "Dashboard URL: http://" in cli
    assert "LOCAL_DASHBOARD_HOST" in cli
    assert '"logs", "-f"' in cli
    assert "harpy" in cli.lower()


@pytest.mark.skipif(os.name != "nt", reason="Windows PATH helpers only")
def test_install_helpers_deduplicate_user_path_and_resolve_install_dir(tmp_path):
    exe = _powershell_executable()
    if exe is None:
        pytest.skip("PowerShell is not installed")

    fake_install = tmp_path / "existing-install"
    (fake_install / "scripts" / "windows").mkdir(parents=True)
    (fake_install / "docker-compose.yml").write_text("name: test\n", encoding="utf-8")
    (fake_install / "scripts" / "windows" / "run-harpy.ps1").write_text("# stub\n", encoding="utf-8")
    (fake_install / "harpy.cmd").write_text("@echo off\n", encoding="utf-8")
    override_dir = tmp_path / "custom-install"

    command = r"""
. $env:HARPY_INSTALL_PS
$plain = Merge-PathValue -ExistingPath 'C:\Windows;C:\Tools\harpy-bot\;D:\x' -Directory 'C:\Tools\harpy-bot'
Write-Output ("PLAIN|" + $plain.Changed + "|" + $plain.Path)
$dup = Merge-PathValue -ExistingPath 'C:\a;C:\Tools\harpy-bot;C:\b;C:\TOOLS\HARPY-BOT\' -Directory 'C:\Tools\harpy-bot'
Write-Output ("DUP|" + $dup.Changed + "|" + $dup.Path)
$new = Merge-PathValue -ExistingPath '' -Directory 'C:\Tools\harpy-bot'
Write-Output ("NEW|" + $new.Changed + "|" + $new.Path)
$default = Resolve-InstallDirectory -Requested '' -PathValue 'C:\Windows;C:\nope' -UserProfile 'C:\Users\tester'
Write-Output ("DEFAULT|" + $default)
$existing = Resolve-InstallDirectory -Requested '' -PathValue ('C:\Windows;' + $env:HARPY_FAKE_INSTALL) -UserProfile 'C:\Users\tester'
Write-Output ("EXISTING|" + $existing)
$override = Resolve-InstallDirectory -Requested $env:HARPY_FAKE_OVERRIDE -PathValue ('C:\Windows;' + $env:HARPY_FAKE_INSTALL) -UserProfile 'C:\Users\tester'
Write-Output ("OVERRIDE|" + $override)
Write-Output ("PROTECTED|" + (Test-ProtectedRelativePath -RelativePath '.ENV') + "|" + (Test-ProtectedRelativePath -RelativePath 'state\keep.txt') + "|" + (Test-ProtectedRelativePath -RelativePath 'logs\a.log') + "|" + (Test-ProtectedRelativePath -RelativePath '.env.example') + "|" + (Test-ProtectedRelativePath -RelativePath 'scripts\windows\run-harpy.ps1'))
Write-Output ("PROTECTED_EXTRA|" + (Test-ProtectedRelativePath -RelativePath 'workspaces') + "|" + (Test-ProtectedRelativePath -RelativePath 'workspaces\123\file.txt') + "|" + (Test-ProtectedRelativePath -RelativePath 'addons') + "|" + (Test-ProtectedRelativePath -RelativePath 'addons\service\docker-compose.yml') + "|" + (Test-ProtectedRelativePath -RelativePath 'services\addons'))
"""
    env = dict(os.environ)
    env["HARPY_INSTALL_PS"] = str(ROOT_INSTALL)
    env["HARPY_FAKE_INSTALL"] = str(fake_install)
    env["HARPY_FAKE_OVERRIDE"] = str(override_dir)
    result = _run_powershell(exe, ["-Command", command], env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    lines = dict(line.split("|", 1) for line in result.stdout.splitlines() if "|" in line)
    assert lines["PLAIN"] == r"False|C:\Windows;C:\Tools\harpy-bot\;D:\x"
    assert lines["DUP"] == r"True|C:\a;C:\Tools\harpy-bot;C:\b"
    assert lines["NEW"] == r"True|C:\Tools\harpy-bot"
    assert lines["DEFAULT"].lower() == r"c:\users\tester\harpy-bot"
    assert lines["EXISTING"].lower() == str(fake_install).lower()
    assert lines["OVERRIDE"].lower() == str(override_dir).lower()
    assert lines["PROTECTED"] == "True|True|True|False|False"
    assert lines["PROTECTED_EXTRA"] == "True|True|True|True|False"


def _create_bundle_zip(
    directory: Path,
    *,
    overrides: dict[str, bytes] | None = None,
    include_malicious_entries: bool = True,
) -> Path:
    zip_path = directory / "harpy-bot-windows-v9.9.9.zip"
    files: dict[str, bytes] = {
        "docker-compose.yml": COMPOSE.read_bytes(),
        "Caddyfile": (REPO_ROOT / "Caddyfile").read_bytes(),
        ".env.example": (REPO_ROOT / ".env.example").read_bytes(),
        "install.ps1": ROOT_INSTALL.read_bytes(),
        "run-harpy.ps1": ROOT_RUN_HARPY.read_bytes(),
        "harpy.cmd": ROOT_HARPY_CMD.read_bytes(),
        "harpy.ps1": ROOT_HARPY_PS1.read_bytes(),
        "scripts/windows/run-harpy.ps1": RUN_HARPY.read_bytes(),
        "scripts/windows/harpy-cli.ps1": HARPY_CLI.read_bytes(),
        "scripts/windows/compose-env.ps1": (WINDOWS_SCRIPTS / "compose-env.ps1").read_bytes(),
        "README.md": b"# bundle readme\n",
    }
    if include_malicious_entries:
        files[".env"] = b"EVIL=1\ndocker compose down -v\n"
        files["state/evil.txt"] = b"evil-state\n"
        files["logs/evil.log"] = b"evil-log\n"
        files["workspaces/evil.txt"] = b"evil-workspace\n"
        files["addons/evil.txt"] = b"evil-addon\n"
    if overrides:
        files.update(overrides)
    with zipfile.ZipFile(zip_path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return zip_path


@pytest.mark.skipif(os.name != "nt", reason="Windows installer behavior only")
def test_installer_updates_in_place_preserving_env_state_and_is_idempotent(tmp_path):
    exe = _powershell_executable()
    if exe is None:
        pytest.skip("PowerShell is not installed")

    zip_path = _create_bundle_zip(tmp_path)
    install_dir = tmp_path / "harpy-bot"
    (install_dir / "state").mkdir(parents=True)
    (install_dir / "logs").mkdir()
    (install_dir / "workspaces" / "111").mkdir(parents=True)
    (install_dir / "addons" / "whatsapp-primary").mkdir(parents=True)
    (install_dir / ".env").write_text("SECRET=keep-me\n", encoding="utf-8")
    (install_dir / "state" / "keep.txt").write_text("keep-state\n", encoding="utf-8")
    (install_dir / "logs" / "old.log").write_text("old-log\n", encoding="utf-8")
    (install_dir / "workspaces" / "111" / "notes.txt").write_text("keep-workspace\n", encoding="utf-8")
    (install_dir / "addons" / "whatsapp-primary" / "docker-compose.yml").write_text(
        "services: {}\n", encoding="utf-8"
    )
    (install_dir / "README.md").write_text("old readme\n", encoding="utf-8")

    args = [
        "-File",
        str(ROOT_INSTALL),
        "-InstallDir",
        str(install_dir),
        "-ZipPath",
        str(zip_path),
        "-SkipRun",
        "-SkipPathRegistration",
        "-SkipTasks",
    ]
    result = _run_powershell(exe, args)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _read(install_dir / ".env") == "SECRET=keep-me\n"
    assert _read(install_dir / "state" / "keep.txt") == "keep-state\n"
    assert not (install_dir / "state" / "evil.txt").exists()
    assert _read(install_dir / "logs" / "old.log") == "old-log\n"
    assert not (install_dir / "logs" / "evil.log").exists()
    assert _read(install_dir / "workspaces" / "111" / "notes.txt") == "keep-workspace\n"
    assert not (install_dir / "workspaces" / "evil.txt").exists()
    assert _read(install_dir / "addons" / "whatsapp-primary" / "docker-compose.yml") == "services: {}\n"
    assert not (install_dir / "addons" / "evil.txt").exists()
    assert _read(install_dir / "README.md") == "# bundle readme\n"
    for relative in (
        "docker-compose.yml",
        "Caddyfile",
        ".env.example",
        "install.ps1",
        "run-harpy.ps1",
        "harpy.cmd",
        "harpy.ps1",
        "scripts/windows/run-harpy.ps1",
        "scripts/windows/harpy-cli.ps1",
        ".harpy-version",
        "logs/install.log",
    ):
        assert (install_dir / relative).is_file(), relative
    assert _read(install_dir / ".harpy-version").strip() == "v9.9.9"
    log = _read(install_dir / "logs" / "install.log")
    assert "existing .env/state/logs preserved" in log
    assert "workspaces/addons preserved" in log
    assert "Skipping Windows User PATH registration" in log

    # Missing host data directories are created without touching existing data.
    fresh_dir = tmp_path / "fresh-install"
    fresh = _run_powershell(
        exe,
        [
            "-File",
            str(ROOT_INSTALL),
            "-InstallDir",
            str(fresh_dir),
            "-ZipPath",
            str(zip_path),
            "-SkipRun",
            "-SkipPathRegistration",
        ],
    )
    assert fresh.returncode == 0, fresh.stdout + fresh.stderr
    for dir_name in ("state", "workspaces", "addons"):
        assert (fresh_dir / dir_name).is_dir(), dir_name
    assert not (fresh_dir / "workspaces" / "evil.txt").exists()
    assert not (fresh_dir / "addons" / "evil.txt").exists()

    # Re-running the installer is idempotent and keeps .env/state untouched.
    second = _run_powershell(exe, args)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _read(install_dir / ".env") == "SECRET=keep-me\n"
    assert _read(install_dir / "state" / "keep.txt") == "keep-state\n"
    assert not (install_dir / "state" / "evil.txt").exists()
    assert _read(install_dir / "workspaces" / "111" / "notes.txt") == "keep-workspace\n"
    assert _read(install_dir / "addons" / "whatsapp-primary" / "docker-compose.yml") == "services: {}\n"


@pytest.mark.skipif(os.name != "nt", reason="Windows installer behavior only")
def test_installer_runs_run_harpy_forwards_skip_tasks_and_propagates_exit_code(tmp_path):
    exe = _powershell_executable()
    if exe is None:
        pytest.skip("PowerShell is not installed")

    calls = tmp_path / "runner-calls.log"
    fake_runner = (
        "param([switch]$SkipTasks)\n"
        "Add-Content -LiteralPath $env:HARPY_RUNNER_CALLS -Value ('RUN SkipTasks=' + $SkipTasks)\n"
        "exit 7\n"
    ).encode("utf-8")
    zip_path = _create_bundle_zip(
        tmp_path,
        overrides={"run-harpy.ps1": fake_runner},
        include_malicious_entries=False,
    )
    install_dir = tmp_path / "install"
    env = dict(os.environ)
    env["HARPY_RUNNER_CALLS"] = str(calls)

    result = _run_powershell(
        exe,
        [
            "-File",
            str(ROOT_INSTALL),
            "-InstallDir",
            str(install_dir),
            "-ZipPath",
            str(zip_path),
            "-SkipPathRegistration",
            "-SkipTasks",
        ],
        env=env,
    )

    assert result.returncode == 7, result.stdout + result.stderr
    assert "RUN SkipTasks=True" in _read(calls)
    log = _read(install_dir / "logs" / "install.log")
    assert "run-harpy.ps1 failed with exit code 7" in log


@pytest.mark.skipif(os.name != "nt", reason="Windows CLI/shim behavior only")
def test_harpy_cli_and_shims_support_all_subcommands(tmp_path):
    exe = _powershell_executable()
    if exe is None:
        pytest.skip("PowerShell is not installed")

    install_dir = tmp_path / "install"
    (install_dir / "scripts" / "windows").mkdir(parents=True)
    shutil.copyfile(HARPY_CLI, install_dir / "scripts" / "windows" / "harpy-cli.ps1")
    shutil.copyfile(WINDOWS_SCRIPTS / "compose-env.ps1", install_dir / "scripts" / "windows" / "compose-env.ps1")
    shutil.copyfile(ROOT_HARPY_CMD, install_dir / "harpy.cmd")
    shutil.copyfile(ROOT_HARPY_PS1, install_dir / "harpy.ps1")
    (install_dir / "docker-compose.yml").write_text("name: test\n", encoding="utf-8")
    (install_dir / ".env").write_text("LOCAL_DASHBOARD_HOST=custom.localhost\n", encoding="utf-8")
    (install_dir / ".harpy-version").write_text("v9.9.9\n", encoding="utf-8")
    (install_dir / "run-harpy.ps1").write_text(
        "param([string]$Foo, [switch]$SkipTasks)\n"
        "Add-Content -LiteralPath (Join-Path $PSScriptRoot 'runner-calls.log') "
        "-Value ('RUN Foo=' + $Foo + ' SkipTasks=' + $SkipTasks)\n"
        "exit 0\n",
        encoding="utf-8",
    )
    (install_dir / "install.ps1").write_text(
        "param([string]$InstallDir, [string]$Version, [switch]$SkipTasks)\n"
        "Add-Content -LiteralPath (Join-Path $PSScriptRoot 'installer-calls.log') "
        "-Value ('INSTALL InstallDir=' + $InstallDir + ' Version=' + $Version + ' SkipTasks=' + $SkipTasks)\n"
        "exit 0\n",
        encoding="utf-8",
    )

    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    _install_fake_docker(fake_bin)
    docker_log = tmp_path / "docker-calls.log"
    other_dir = tmp_path / "other"
    other_dir.mkdir()

    env = dict(os.environ)
    env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
    env["HARPY_FAKE_DOCKER_LOG"] = str(docker_log)

    # status through the PowerShell shim, from an unrelated working directory.
    status = _run_powershell(
        exe, ["-File", str(install_dir / "harpy.ps1"), "status"], env=env, cwd=other_dir
    )
    assert status.returncode == 0, status.stdout + status.stderr
    assert "Dashboard URL: http://custom.localhost" in status.stdout
    assert "Installed release: v9.9.9" in status.stdout
    assert "HarpyBot install:" in status.stdout

    # logs via the cmd.exe shim.
    logs = subprocess.run(
        ["cmd.exe", "/c", str(install_dir / "harpy.cmd"), "logs", "worker"],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(other_dir),
        timeout=90,
    )
    assert logs.returncode == 0, logs.stdout + logs.stderr

    calls = [line.strip() for line in _read(docker_log).splitlines()]
    assert len(calls) == 2, calls
    assert re.search(r"compose .* ps$", calls[0])
    assert re.search(r"compose .* logs -f worker$", calls[1])
    assert "--env-file" in calls[0]

    # restart recreates all containers or one service; stop halts them cleanly.
    # Neither touches .env, state/ nor Docker volumes.
    (install_dir / "state").mkdir()
    (install_dir / "state" / "keep.txt").write_text("keep-state\n", encoding="utf-8")
    env_before = _read(install_dir / ".env")

    restart_all = _run_powershell(
        exe, ["-File", str(install_dir / "harpy.ps1"), "restart"], env=env, cwd=other_dir
    )
    assert restart_all.returncode == 0, restart_all.stdout + restart_all.stderr
    restart_one = _run_powershell(
        exe,
        ["-File", str(install_dir / "harpy.ps1"), "restart", "hermes"],
        env=env,
        cwd=other_dir,
    )
    assert restart_one.returncode == 0, restart_one.stdout + restart_one.stderr
    stop = _run_powershell(
        exe, ["-File", str(install_dir / "harpy.ps1"), "stop"], env=env, cwd=other_dir
    )
    assert stop.returncode == 0, stop.stdout + stop.stderr

    calls = [line.strip() for line in _read(docker_log).splitlines()]
    assert len(calls) == 5, calls
    assert re.search(r"compose .* up -d --force-recreate$", calls[2])
    assert re.search(r"compose .* up -d --force-recreate hermes$", calls[3])
    assert re.search(r"compose .* stop$", calls[4])
    for call in calls[2:]:
        assert "--env-file" in call
        assert "--project-directory" in call
        assert "--volumes" not in call
        assert not re.search(r"\bdown\b", call)
    assert _read(install_dir / ".env") == env_before
    assert _read(install_dir / "state" / "keep.txt") == "keep-state\n"

    # Invalid restart/stop arguments are rejected before touching docker.
    for bad_args in (
        ["restart", "--remove-orphans"],
        ["restart", "hermes", "worker"],
        ["restart", "bad;name"],
        ["stop", "worker"],
    ):
        invalid = _run_powershell(
            exe,
            ["-File", str(install_dir / "harpy.ps1"), *bad_args],
            env=env,
            cwd=other_dir,
        )
        assert invalid.returncode == 2, (bad_args, invalid.stdout + invalid.stderr)
    assert [line.strip() for line in _read(docker_log).splitlines()] == calls

    # Default command and `start` forward arguments to run-harpy.ps1.
    default_start = _run_powershell(
        exe, ["-File", str(install_dir / "harpy.ps1")], env=env, cwd=other_dir
    )
    assert default_start.returncode == 0, default_start.stdout + default_start.stderr
    explicit_start = _run_powershell(
        exe,
        ["-File", str(install_dir / "harpy.ps1"), "start", "-Foo", "abc", "-SkipTasks"],
        env=env,
        cwd=other_dir,
    )
    assert explicit_start.returncode == 0, explicit_start.stdout + explicit_start.stderr
    # Positional version + -SkipTasks via the cmd shim.
    update = subprocess.run(
        ["cmd.exe", "/c", str(install_dir / "harpy.cmd"), "update", "v1.2.0", "-SkipTasks"],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(other_dir),
        timeout=90,
    )
    assert update.returncode == 0, update.stdout + update.stderr
    version_flag = _run_powershell(
        exe,
        ["-File", str(install_dir / "harpy.ps1"), "update", "-Version", "v1.3.0"],
        env=env,
        cwd=other_dir,
    )
    assert version_flag.returncode == 0, version_flag.stdout + version_flag.stderr

    runner_calls = _read(install_dir / "runner-calls.log").splitlines()
    assert "RUN Foo= SkipTasks=False" in runner_calls
    assert "RUN Foo=abc SkipTasks=True" in runner_calls
    installer_calls = _read(install_dir / "installer-calls.log").splitlines()
    assert any(
        line.startswith(f"INSTALL InstallDir={install_dir} Version=v1.2.0 SkipTasks=True")
        for line in installer_calls
    ), installer_calls
    assert any(
        line.startswith(f"INSTALL InstallDir={install_dir} Version=v1.3.0 SkipTasks=False")
        for line in installer_calls
    ), installer_calls

    help_result = _run_powershell(
        exe, ["-File", str(install_dir / "harpy.ps1"), "help"], env=env, cwd=other_dir
    )
    assert help_result.returncode == 0
    assert "Usage:" in help_result.stdout
    assert "harpy restart" in help_result.stdout
    assert "harpy stop" in help_result.stdout

    unknown = _run_powershell(
        exe, ["-File", str(install_dir / "harpy.ps1"), "nope"], env=env, cwd=other_dir
    )
    assert unknown.returncode == 2
    assert "unknown command" in (unknown.stdout + unknown.stderr)


# ── Windows PowerShell 5.1 native stderr handling ────────────────────────────

_VALID_ENV = (
    "AWS_ACCESS_KEY_ID=real-aws-key\n"
    "AWS_SECRET_ACCESS_KEY=real-aws-secret\n"
    "SQS_QUEUE_URL=https://sqs.sa-east-1.amazonaws.com/111122223333/harpy-bot-queue\n"
    "TELEGRAM_BOT_TOKEN=123456:real-token\n"
    "DEEPSEEK_API_KEY=sk-real-deepseek-key\n"
    "LLM_MODEL=deepseek-flash\n"
    "HERMES_DEFAULT_API_KEY=default-key-0123456789abcdef\n"
    "HERMES_ADMIN_API_KEY=admin-key-0123456789abcdef\n"
    "HERMES_GUEST_API_KEY=guest-key-0123456789abcdef\n"
    "HERMES_CASA_API_KEY=casa-key-0123456789abcdef\n"
    "HERMES_PARTNER_API_KEY=partner-key-0123456789abcdef\n"
    "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD=strong-password\n"
    "HERMES_DASHBOARD_BASIC_AUTH_SECRET=0123456789abcdef0123456789abcdef\n"
    "LOCAL_DASHBOARD_HOST=harpy.localhost\n"
)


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


_POWERSHELL_SHELLS = _available_powershells() or [("none", "")]


def _install_fake_docker_with_stderr(bin_dir: Path) -> None:
    """Fake docker that writes compose progress to stderr like the real CLI."""
    if os.name == "nt":
        content = (
            b"@echo off\r\n"
            b"if \"%1\"==\"info\" exit /b 0\r\n"
            b"echo FAKE-DOCKER %*>>\"%HARPY_FAKE_DOCKER_LOG%\"\r\n"
            b"echo Image harness Pulling 1>&2\r\n"
            b"echo Container harness Started 1>&2\r\n"
            b"if \"%HARPY_FAKE_DOCKER_EXIT%\"==\"\" exit /b 0\r\n"
            b"exit /b %HARPY_FAKE_DOCKER_EXIT%\r\n"
        )
        (bin_dir / "docker.cmd").write_bytes(content)
    else:
        content = (
            "#!/bin/sh\n"
            'if [ "$1" = "info" ]; then exit 0; fi\n'
            "printf 'FAKE-DOCKER %s\\n' \"$*\" >> \"$HARPY_FAKE_DOCKER_LOG\"\n"
            'echo "Image harness Pulling" >&2\n'
            'echo "Container harness Started" >&2\n'
            'exit "${HARPY_FAKE_DOCKER_EXIT:-0}"\n'
        )
        path = bin_dir / "docker"
        path.write_text(content, encoding="ascii")
        path.chmod(0o755)


def _stderr_env(fake_bin: Path, docker_log: Path, exit_code: str = "0") -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
    env["HARPY_FAKE_DOCKER_LOG"] = str(docker_log)
    env["HARPY_FAKE_DOCKER_EXIT"] = exit_code
    return env


@pytest.mark.parametrize(
    "shell_name,exe", _POWERSHELL_SHELLS, ids=[name for name, _ in _POWERSHELL_SHELLS]
)
def test_run_harpy_handles_docker_stderr_under_stop_preference(tmp_path, shell_name, exe):
    if not exe:
        pytest.skip("PowerShell is not installed")
    repo, fake_bin, docker_log = _setup_runner_repo(tmp_path)
    (repo / ".env").write_text(_VALID_ENV, encoding="utf-8")
    _install_fake_docker_with_stderr(fake_bin)
    run_log = tmp_path / "run-harpy.log"
    env = _stderr_env(fake_bin, docker_log)

    result = _run_powershell(
        exe,
        ["-File", str(RUN_HARPY), "-RepoRoot", str(repo), "-SkipTasks", "-LogFile", str(run_log)],
        env=env,
    )

    assert result.returncode == 0, f"{shell_name}: {result.stdout}{result.stderr}"
    combined = result.stdout + result.stderr
    assert "NativeCommandError" not in combined
    log = _read(run_log)
    assert "docker: Image harness Pulling" in log
    assert "docker: Container harness Started" in log
    assert "Dashboard URL: http://harpy.localhost" in log
    calls = [line.strip() for line in _read(docker_log).splitlines() if "harpy-tailscale" not in line]
    assert len(calls) == 3, calls
    assert re.search(r"compose .* pull$", calls[0])
    assert re.search(r"compose .* up -d --remove-orphans$", calls[1])
    assert re.search(r"compose .* ps$", calls[2])


@pytest.mark.parametrize(
    "shell_name,exe", _POWERSHELL_SHELLS, ids=[name for name, _ in _POWERSHELL_SHELLS]
)
def test_run_harpy_detects_docker_failure_from_exit_code_with_stderr(tmp_path, shell_name, exe):
    if not exe:
        pytest.skip("PowerShell is not installed")
    repo, fake_bin, docker_log = _setup_runner_repo(tmp_path)
    (repo / ".env").write_text(_VALID_ENV, encoding="utf-8")
    _install_fake_docker_with_stderr(fake_bin)
    run_log = tmp_path / "run-harpy.log"
    env = _stderr_env(fake_bin, docker_log, exit_code="1")

    result = _run_powershell(
        exe,
        ["-File", str(RUN_HARPY), "-RepoRoot", str(repo), "-SkipTasks", "-LogFile", str(run_log)],
        env=env,
    )

    assert result.returncode == 1, f"{shell_name}: {result.stdout}{result.stderr}"
    combined = result.stdout + result.stderr
    assert "NativeCommandError" not in combined
    log = _read(run_log)
    assert "docker: Image harness Pulling" in log
    assert "docker compose pull failed (exit code 1)" in log
    calls = [line.strip() for line in _read(docker_log).splitlines() if "harpy-tailscale" not in line]
    assert len(calls) == 1, calls
    assert re.search(r"compose .* pull$", calls[0])


@pytest.mark.parametrize(
    "shell_name,exe", _POWERSHELL_SHELLS, ids=[name for name, _ in _POWERSHELL_SHELLS]
)
def test_harpy_cli_handles_docker_stderr_under_stop_preference(tmp_path, shell_name, exe):
    if not exe:
        pytest.skip("PowerShell is not installed")
    install_dir = tmp_path / "install"
    (install_dir / "scripts" / "windows").mkdir(parents=True)
    shutil.copyfile(HARPY_CLI, install_dir / "scripts" / "windows" / "harpy-cli.ps1")
    shutil.copyfile(WINDOWS_SCRIPTS / "compose-env.ps1", install_dir / "scripts" / "windows" / "compose-env.ps1")
    shutil.copyfile(ROOT_HARPY_PS1, install_dir / "harpy.ps1")
    (install_dir / "docker-compose.yml").write_text("name: test\n", encoding="utf-8")
    (install_dir / ".env").write_text("LOCAL_DASHBOARD_HOST=harpy.localhost\n", encoding="utf-8")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _install_fake_docker_with_stderr(fake_bin)
    docker_log = tmp_path / "docker-calls.log"
    env = _stderr_env(fake_bin, docker_log)

    for args in (["status"], ["restart"], ["restart", "hermes"], ["stop"], ["logs", "worker"]):
        result = _run_powershell(
            exe, ["-File", str(install_dir / "harpy.ps1"), *args], env=env
        )
        assert result.returncode == 0, (shell_name, args, result.stdout + result.stderr)
        assert "NativeCommandError" not in (result.stdout + result.stderr)
        assert "Image harness Pulling" in result.stderr

    calls = [line.strip() for line in _read(docker_log).splitlines()]
    assert len(calls) == 5, calls
    assert re.search(r"compose .* ps$", calls[0])
    assert re.search(r"compose .* up -d --force-recreate$", calls[1])
    assert re.search(r"compose .* up -d --force-recreate hermes$", calls[2])
    assert re.search(r"compose .* stop$", calls[3])
    assert re.search(r"compose .* logs -f worker$", calls[4])

    # Non-zero exit codes propagate instead of surfacing NativeCommandError.
    env = _stderr_env(fake_bin, docker_log, exit_code="3")
    failed = _run_powershell(
        exe, ["-File", str(install_dir / "harpy.ps1"), "restart"], env=env
    )
    assert failed.returncode == 3, f"{shell_name}: {failed.stdout}{failed.stderr}"
    assert "NativeCommandError" not in (failed.stdout + failed.stderr)


@pytest.mark.parametrize(
    "shell_name,exe", _POWERSHELL_SHELLS, ids=[name for name, _ in _POWERSHELL_SHELLS]
)
def test_start_stack_and_rollback_handle_docker_stderr_under_stop_preference(
    tmp_path, shell_name, exe
):
    if not exe:
        pytest.skip("PowerShell is not installed")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _install_fake_docker_with_stderr(fake_bin)
    docker_log = tmp_path / "docker-calls.log"
    env = _stderr_env(fake_bin, docker_log)

    stack_repo = tmp_path / "stack"
    stack_repo.mkdir()
    shutil.copyfile(COMPOSE, stack_repo / "docker-compose.yml")
    (stack_repo / ".env").write_text(_VALID_ENV, encoding="utf-8")
    stack_log = tmp_path / "stack.log"
    stack = _run_powershell(
        exe,
        [
            "-File",
            str(WINDOWS_SCRIPTS / "start-stack.ps1"),
            "-RepoRoot",
            str(stack_repo),
            "-DockerWaitSeconds",
            "5",
            "-PollSeconds",
            "1",
            "-LogFile",
            str(stack_log),
        ],
        env=env,
    )
    assert stack.returncode == 0, f"{shell_name}: {stack.stdout}{stack.stderr}"
    assert "NativeCommandError" not in (stack.stdout + stack.stderr)
    assert "docker: Image harness Pulling" in _read(stack_log)

    rollback_repo = tmp_path / "rollback"
    rollback_repo.mkdir()
    shutil.copyfile(COMPOSE, rollback_repo / "docker-compose.yml")
    (rollback_repo / ".env").write_text(_VALID_ENV + "HARPY_VERSION=latest\n", encoding="utf-8")
    rollback_log = tmp_path / "rollback.log"
    rollback = _run_powershell(
        exe,
        [
            "-File",
            str(WINDOWS_SCRIPTS / "rollback.ps1"),
            "-Version",
            "1.2.3",
            "-RepoRoot",
            str(rollback_repo),
            "-LogFile",
            str(rollback_log),
        ],
        env=env,
    )
    assert rollback.returncode == 0, f"{shell_name}: {rollback.stdout}{rollback.stderr}"
    assert "NativeCommandError" not in (rollback.stdout + rollback.stderr)
    rollback_text = _read(rollback_log)
    assert "docker: Image harness Pulling" in rollback_text
    assert "HARPY_VERSION=1.2.3" in _read(rollback_repo / ".env")
    calls = [line.strip() for line in _read(docker_log).splitlines()]
    assert any(re.search(r"compose .* pull hermes hermes-dashboard worker$", call) for call in calls)
    assert any(
        re.search(
            r"compose .* up -d --force-recreate hermes hermes-dashboard worker$", call
        )
        for call in calls
    )


# --- Android noVNC URL and the boot-time Tailscale race ----------------------

_NOVNC_FAKE_DOCKER = """#!/bin/sh
echo "FAKE-DOCKER $*" >> "$HARPY_FAKE_DOCKER_LOG"
case "$1" in
  inspect)
    if [ -f "$FAKE_TS_UP" ]; then echo true; else echo false; fi ;;
  exec)
    case "$4" in
      status) echo '{"BackendState":"Running","Self":{"DNSName":"harpy-browser.example.ts.net."}}' ;;
      serve) if [ "$5" = "status" ]; then echo '{}'; fi ;;
    esac ;;
esac
exit 0
"""


def _run_novnc_scenario(tmp_path: Path, initial: str, up_after_sync: bool) -> tuple[str, list[str]]:
    exe = _powershell_executable()
    assert exe is not None
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copyfile(COMPOSE, repo / "docker-compose.yml")
    env_file = repo / ".env"
    env_file.write_text(f"A=1\nHARPY_MOBILE_NOVNC_URL={initial}\n", encoding="utf-8")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    if os.name == "nt":
        pytest.skip("scenario uses a POSIX fake docker")
    docker = fake_bin / "docker"
    docker.write_text(_NOVNC_FAKE_DOCKER, encoding="ascii")
    docker.chmod(0o755)
    up_flag = tmp_path / "ts-up"
    script = tmp_path / "scenario.ps1"
    after = f"New-Item -ItemType File -Force '{up_flag}' | Out-Null\n" if up_after_sync else ""
    script.write_text(
        f". '{WINDOWS_SCRIPTS / 'tailscale-novnc.ps1'}'\n"
        f"Sync-AndroidNoVncUrl -EnvFile '{env_file}'\n"
        + after
        + f"$null = Update-AndroidNoVncAfterPublish -EnvFile '{env_file}'\n",
        encoding="utf-8",
    )
    log = tmp_path / "docker.log"
    env = dict(os.environ)
    env.update(
        PATH=str(fake_bin) + os.pathsep + env.get("PATH", ""),
        HARPY_FAKE_DOCKER_LOG=str(log),
        FAKE_TS_UP=str(up_flag),
        HARPY_TAILSCALE_WAIT_SECONDS="1",
        HARPY_TAILSCALE_POLL_SECONDS="0.2",
    )
    if not up_after_sync:
        up_flag.touch()
    result = subprocess.run([exe, "-NoProfile", "-File", str(script)], env=env, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return env_file.read_text(encoding="utf-8"), calls


def test_novnc_url_uses_tailscale_when_node_is_ready(tmp_path):
    if _powershell_executable() is None:
        pytest.skip("PowerShell is not installed")
    text, calls = _run_novnc_scenario(tmp_path, "http://127.0.0.1:6080", up_after_sync=False)
    assert "HARPY_MOBILE_NOVNC_URL=https://harpy-browser.example.ts.net:6080" in text
    assert not any("--no-deps" in call for call in calls)


def test_novnc_url_recovers_when_tailscale_becomes_ready_after_sync(tmp_path):
    if _powershell_executable() is None:
        pytest.skip("PowerShell is not installed")
    text, calls = _run_novnc_scenario(tmp_path, "http://127.0.0.1:6080", up_after_sync=True)
    assert "HARPY_MOBILE_NOVNC_URL=https://harpy-browser.example.ts.net:6080" in text
    assert any(re.search(r"compose .* up -d --no-deps hermes$", call) for call in calls), calls


def test_novnc_url_manual_override_survives_boot_race(tmp_path):
    if _powershell_executable() is None:
        pytest.skip("PowerShell is not installed")
    text, calls = _run_novnc_scenario(tmp_path, "https://custom.example:9999", up_after_sync=True)
    assert "HARPY_MOBILE_NOVNC_URL=https://custom.example:9999" in text
    assert not any("--no-deps" in call for call in calls)
