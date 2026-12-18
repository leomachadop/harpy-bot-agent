"""Regression checks for zero-friction Windows setup, volumes and public-image hygiene."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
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
README = REPO_ROOT / "README.md"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _powershell_executable() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


def _run_powershell(exe: str, args: list[str], *, env: dict[str, str] | None = None):
    command = [exe, "-NoProfile", "-NonInteractive"]
    if os.name == "nt":
        command += ["-ExecutionPolicy", "Bypass"]
    command += args
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        env=env,
        timeout=90,
    )


# ── Persistent volume protection ─────────────────────────────────────────────


def test_hermes_volume_is_pinned_with_explicit_name():
    compose = _read(COMPOSE)
    volumes_section = compose[compose.index("\nvolumes:\n") + 1:]

    assert re.search(r"^  hermes_data:\n    name: harpy_hermes_data\s*$", volumes_section, re.M)
    # Both Hermes containers still mount the named volume at /opt/data.
    assert compose.count("- hermes_data:/opt/data") == 2


def test_no_windows_script_ever_removes_docker_volumes():
    scripts = sorted(WINDOWS_SCRIPTS.glob("*.ps1"))
    assert scripts, "expected scripts under scripts/windows"
    # The root-level entrypoint wrapper must keep the same guarantees.
    assert ROOT_RUN_HARPY.is_file()
    scripts.append(ROOT_RUN_HARPY)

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
    assert worker_dockerfile.splitlines()[0].strip() == "FROM python:3.15-slim"

    requirements = _read(REPO_ROOT / "requirements.txt")
    assert "boto3>=1.45,<2" in requirements
    assert "httpx>=0.29,<1" in requirements
    dev_requirements = _read(REPO_ROOT / "requirements-dev.txt")
    assert "pytest>=9,<10" in dev_requirements

    for workflow_path in (CI_WORKFLOW, RELEASE_WORKFLOW):
        workflow = _read(workflow_path)
        assert 'python-version: "3.15"' in workflow
        assert 'python-version: "3.13"' not in workflow


# ── Windows runner (run-harpy.ps1) ───────────────────────────────────────────


def test_run_harpy_script_has_required_features():
    script = _read(RUN_HARPY)

    # 1. Docker Desktop check / start / wait.
    assert "Docker Desktop.exe" in script
    assert "Start-Process" in script
    assert "Test-DockerReady" in script
    assert "docker info" in script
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
        "OPENROUTER_API_KEY",
        "HERMES_DEFAULT_API_KEY",
        "HERMES_ADMIN_API_KEY",
        "HERMES_GUEST_API_KEY",
        "HERMES_CASA_API_KEY",
        "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD",
    ):
        assert key in script
    assert "Required variables in .env are still empty or placeholder" in script

    # 3. Safe start/update: pull + up -d --remove-orphans, no local build.
    assert "@(\"pull\")" in script
    assert '@("up", "-d", "--remove-orphans")' in script
    assert "--build" not in script

    # 4. Idempotent Task Scheduler setup with -SkipTasks.
    assert "$SkipTasks" in script
    assert "register-tasks.ps1" in script
    assert "-StackTrigger Startup" in script
    assert "-WatchdogTrigger Logon" in script

    # 5. Status summary.
    assert "ps 2>&1" in script
    assert "Dashboard URL: http://" in script
    assert "LOCAL_DASHBOARD_HOST" in script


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
    exe = _powershell_executable()
    if exe is None:
        pytest.skip("PowerShell is not installed")

    command = (
        "$tokens = $null; $errors = $null; "
        "[System.Management.Automation.Language.Parser]::ParseFile($env:HARPY_PS_FILE, [ref]$tokens, [ref]$errors) | Out-Null; "
        "if ($errors -and $errors.Count -gt 0) { $errors | ForEach-Object { Write-Output $_.Message }; exit 1 }"
    )
    scripts = sorted(WINDOWS_SCRIPTS.glob("*.ps1")) + [ROOT_RUN_HARPY]
    for script in scripts:
        env = dict(os.environ, HARPY_PS_FILE=str(script))
        result = _run_powershell(exe, ["-Command", command], env=env)
        assert result.returncode == 0, f"{script.name}: {result.stdout}{result.stderr}"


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
    assert env_text.count("NEW_TEMPLATE_SETTING=demo-value") == 1
    assert "MY_CUSTOM_VALUENEW_TEMPLATE_SETTING" not in env_text
    secret_line = next(
        line for line in env_text.splitlines() if line.startswith("HERMES_DASHBOARD_BASIC_AUTH_SECRET=")
    )
    secret = secret_line.split("=", 1)[1]
    assert re.fullmatch(r"[0-9a-f]{64}", secret)

    calls = [line.strip() for line in docker_log.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 3, calls
    assert re.search(r"compose .* pull$", calls[0])
    assert re.search(r"compose .* up -d --remove-orphans$", calls[1])
    assert re.search(r"compose .* ps$", calls[2])
    assert not any(re.search(r"\bdown\b", call) for call in calls)

    log = _read(repo / "logs" / "run-harpy.log")
    assert "Appending new variable from .env.example: NEW_TEMPLATE_SETTING" in log
    assert "Generated HERMES_DASHBOARD_BASIC_AUTH_SECRET in .env" in log
    assert "Dashboard URL: http://custom.localhost" in log

    # Re-running is idempotent: the secret and appended keys stay unchanged.
    second = _run_harpy(repo, fake_bin, docker_log)
    assert second.returncode == 0, second.stdout + second.stderr
    env_after = _read(repo / ".env")
    assert env_after == env_text
    assert docker_log.read_text(encoding="utf-8").count("--remove-orphans") == 2


def test_root_run_harpy_runs_from_bundle_root_and_forwards_parameters(tmp_path):
    if _powershell_executable() is None:
        pytest.skip("PowerShell is not installed")

    bundle = tmp_path / "bundle"
    (bundle / "scripts" / "windows").mkdir(parents=True)
    shutil.copyfile(COMPOSE, bundle / "docker-compose.yml")
    shutil.copyfile(REPO_ROOT / ".env.example", bundle / ".env.example")
    shutil.copyfile(ROOT_RUN_HARPY, bundle / "run-harpy.ps1")
    shutil.copyfile(RUN_HARPY, bundle / "scripts" / "windows" / "run-harpy.ps1")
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
    calls = [line.strip() for line in docker_log.read_text(encoding="utf-8").splitlines()]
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
