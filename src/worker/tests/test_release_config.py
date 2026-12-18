"""Regression checks for the automated release pipeline, GHCR images and Watchtower."""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"
COMPOSE = REPO_ROOT / "docker-compose.yml"
COMPOSE_DEV = REPO_ROOT / "docker-compose.dev.yml"
ENV_EXAMPLE = REPO_ROOT / ".env.example"
ROLLBACK_SCRIPT = REPO_ROOT / "scripts" / "windows" / "rollback.ps1"
NEXT_VERSION_SCRIPT = REPO_ROOT / "scripts" / "ci" / "next_version.py"

_SECTION_END = re.compile(r"^(?:[a-z][a-z0-9_-]*:|  [a-z][a-z0-9_-]*:)\s*$")
_GITHUB_SERVICES = ("hermes", "hermes-dashboard", "worker")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _compose_section(compose: str, service: str) -> str:
    lines = compose.splitlines()
    start = lines.index(f"  {service}:")
    body: list[str] = []
    for line in lines[start + 1:]:
        if _SECTION_END.match(line):
            break
        body.append(line)
    return "\n".join(body)


@pytest.fixture(scope="module")
def next_version_module():
    spec = importlib.util.spec_from_file_location("harpy_next_version", NEXT_VERSION_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


# ── Release workflow ─────────────────────────────────────────────────────────


def test_release_workflow_runs_tests_before_releasing_on_main():
    workflow = _read(RELEASE_WORKFLOW)

    assert "push:" in workflow
    assert "branches:\n      - main" in workflow
    assert workflow.index("  test:") < workflow.index("  release:")
    assert "needs: test" in workflow
    assert "python -m pytest" in workflow
    assert "python scripts/ci/next_version.py" in workflow
    assert "GITHUB_OUTPUT" in workflow
    assert "fetch-depth: 0" in workflow
    assert "fetch-tags: true" in workflow


def test_release_workflow_creates_tag_and_release_with_auto_notes():
    workflow = _read(RELEASE_WORKFLOW)
    release = workflow[workflow.index("  release:"):]

    assert "contents: write" in release
    assert "packages: write" in release
    assert "secrets.GITHUB_TOKEN" in release
    assert 'git tag "$TAG" "$GITHUB_SHA"' in release
    assert 'git push origin "$TAG"' in release
    assert "gh release create" in release
    assert "--generate-notes" in release
    assert "--verify-tag" in release
    assert "steps.version.outputs.should_release == 'true'" in release


def test_release_workflow_packages_and_attaches_windows_runtime_bundle():
    workflow = _read(RELEASE_WORKFLOW)
    release = workflow[workflow.index("  release:"):]

    create_step = release.index("Create Git tag and GitHub Release")
    bundle_step = release.index("Package and attach Windows runtime bundle")
    login_step = release.index("Log in to GitHub Container Registry")
    assert create_step < bundle_step < login_step
    block = release[bundle_step:login_step]

    assert "steps.version.outputs.should_release == 'true'" in block
    assert 'asset="harpy-bot-windows-${TAG}.zip"' in block
    assert "git archive --format=zip --output=\"$asset\" HEAD --" in block
    for path in (
        "docker-compose.yml",
        "Caddyfile",
        ".env.example",
        "install.ps1",
        "run-harpy.ps1",
        "harpy.cmd",
        "harpy.ps1",
        "scripts/windows",
        "README.md",
    ):
        assert path in block
    assert 'gh release upload "$TAG" "$asset" --clobber' in block


def test_release_workflow_publishes_ghcr_images_with_gha_cache_and_tags():
    workflow = _read(RELEASE_WORKFLOW)

    assert "REGISTRY: ghcr.io" in workflow
    assert "IMAGE_OWNER: leomachadop" in workflow
    assert "WORKER_IMAGE: harpy-bot-worker" in workflow
    assert "HERMES_IMAGE_NAME: harpy-bot-hermes" in workflow
    assert "docker/login-action@v3" in workflow
    assert "docker/setup-buildx-action@v3" in workflow

    for image, scope, context in (
        ("WORKER_IMAGE", "worker", "context: ."),
        ("HERMES_IMAGE_NAME", "hermes", "context: ./docker/hermes"),
    ):
        assert f"/${{{{ env.{image} }}}}:${{{{ steps.version.outputs.version }}}}" in workflow
        assert f"/${{{{ env.{image} }}}}:${{{{ steps.version.outputs.major_minor }}}}" in workflow
        assert f"/${{{{ env.{image} }}}}:latest" in workflow
        assert f"cache-from: type=gha,scope={scope}" in workflow
        assert f"cache-to: type=gha,mode=max,scope={scope}" in workflow
        assert context in workflow

    assert "docker/build-push-action@v6" in workflow
    assert workflow.count("push: true") == 2


# ── Conventional Commits version computation ─────────────────────────────────


def test_bump_detection_from_conventional_commits(next_version_module):
    bump = next_version_module.bump_for_commit

    assert bump("feat: add watchtower") == "minor"
    assert bump("feat(compose): add watchtower") == "minor"
    assert bump("fix: retry visibility") == "patch"
    assert bump("fix(worker): handle timeout") == "patch"
    assert bump("perf: speed up polling") == "patch"
    assert bump("feat!: drop legacy payload") == "major"
    assert bump("fix(api)!: change contract") == "major"
    assert bump("fix: change contract", "Details\n\nBREAKING CHANGE: contract changed\n") == "major"
    assert bump("feat: change contract", "BREAKING-CHANGE: contract changed") == "major"
    for ignored in (
        "docs: update readme",
        "chore: bump deps",
        "ci: tweak workflow",
        "refactor: tidy parser",
        "test: add case",
        "style: format",
        "build: update dockerfile",
        "Merge pull request #1 from leomachadop/branch",
        "not a conventional commit",
        "feat:",
    ):
        assert bump(ignored) is None, ignored


def test_highest_bump_wins_across_commits(next_version_module):
    bump_for_commits = next_version_module.bump_for_commits

    assert bump_for_commits([("docs: notes", ""), ("chore: cleanup", "")]) is None
    assert bump_for_commits([("fix: a", ""), ("fix: b", "")]) == "patch"
    assert bump_for_commits([("fix: a", ""), ("feat: b", ""), ("docs: c", "")]) == "minor"
    assert bump_for_commits([("feat: a", ""), ("fix!: b", "")]) == "major"
    assert bump_for_commits([("feat: a", ""), ("chore: b", "\nBREAKING CHANGE: c\n")]) == "major"


@pytest.mark.parametrize(
    ("last_tag", "bump", "expected"),
    [
        (None, "patch", "1.0.0"),
        (None, "minor", "1.0.0"),
        (None, "major", "1.0.0"),
        ("v1.2.3", "patch", "1.2.4"),
        ("v1.2.3", "minor", "1.3.0"),
        ("v1.2.3", "major", "2.0.0"),
        ("v1.9.9", "minor", "1.10.0"),
        ("v0.0.9", "patch", "0.0.10"),
        ("v1.2.3", None, None),
        (None, None, None),
    ],
)
def test_compute_next_version(next_version_module, last_tag, bump, expected):
    assert next_version_module.compute_next_version(last_tag, bump) == expected


def test_compute_next_version_rejects_invalid_tag(next_version_module):
    with pytest.raises(ValueError):
        next_version_module.compute_next_version("1.2.3", "patch")


def _git(repo: Path, *args: str) -> str:
    env = dict(os.environ)
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return result.stdout


def test_build_outputs_uses_last_semver_tag_and_skips_docs_only(next_version_module, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "checkout", "-B", "main")
    _git(repo, "commit", "--allow-empty", "-m", "chore: init")
    # Non-semver and prerelease tags must be ignored when picking the last tag.
    _git(repo, "tag", "v0.0.1")
    _git(repo, "tag", "v1.2.3")
    _git(repo, "tag", "v1.3.0-rc.1")
    _git(repo, "tag", "release-2026")

    _git(repo, "commit", "--allow-empty", "-m", "feat(api): add endpoint", "-m", "BREAKING CHANGE: v2")
    outputs, bump, last_tag = next_version_module.build_outputs(repo)
    assert last_tag == "v1.2.3"
    assert bump == "major"
    assert outputs == {
        "should_release": "true",
        "version": "2.0.0",
        "tag": "v2.0.0",
        "major_minor": "2.0",
        "previous_tag": "v1.2.3",
    }

    _git(repo, "tag", "v2.0.0")
    _git(repo, "commit", "--allow-empty", "-m", "docs: update guide")
    outputs, bump, last_tag = next_version_module.build_outputs(repo)
    assert last_tag == "v2.0.0"
    assert bump is None
    assert outputs == {
        "should_release": "false",
        "version": "",
        "tag": "",
        "major_minor": "",
        "previous_tag": "v2.0.0",
    }


def test_main_writes_github_output(next_version_module, tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "commit", "--allow-empty", "-m", "feat: first feature")
    output_file = tmp_path / "github-output.txt"

    code = next_version_module.main(["--repo", str(repo), "--github-output", str(output_file)])

    assert code == 0
    lines = output_file.read_text(encoding="utf-8").splitlines()
    assert "should_release=true" in lines
    assert "version=1.0.0" in lines
    assert "tag=v1.0.0" in lines
    assert "major_minor=1.0" in lines
    assert "previous_tag=" in lines
    assert "1.0.0" in capsys.readouterr().out


# ── Compose images, dev override and Watchtower ──────────────────────────────


def test_base_compose_uses_ghcr_images_and_has_no_build():
    compose = _read(COMPOSE)

    assert "image: ghcr.io/leomachadop/harpy-bot-hermes:${HARPY_VERSION:-latest}" in compose
    assert "image: ghcr.io/leomachadop/harpy-bot-worker:${HARPY_VERSION:-latest}" in compose
    assert "${HARPY_VERSION:-latest}" in compose
    assert "build:" not in compose
    # Both hermes and hermes-dashboard run the same derived Hermes image.
    assert compose.count("ghcr.io/leomachadop/harpy-bot-hermes:${HARPY_VERSION:-latest}") == 2


def test_dev_override_builds_custom_images_locally():
    dev = _read(COMPOSE_DEV)

    for service, context in (
        ("hermes", "context: ./docker/hermes"),
        ("worker", "context: ."),
    ):
        section = _compose_section(dev, service)
        assert "build:" in section
        assert context in section

    assert "image: harpy-bot-hermes:local" in dev
    assert "image: harpy-bot-worker:local" in dev
    assert "dockerfile: docker/worker/Dockerfile" in dev
    # Local builds must never be replaced by Watchtower.
    assert 'com.centurylinklabs.watchtower.enable: "false"' in dev


def test_watchtower_is_label_only_polls_from_env_and_cleans_up():
    compose = _read(COMPOSE)
    watchtower = _compose_section(compose, "watchtower")

    assert "image: nickfedor/watchtower:1.25.1" in watchtower
    assert "restart: unless-stopped" in watchtower
    assert 'WATCHTOWER_LABEL_ENABLE: "true"' in watchtower
    assert "WATCHTOWER_POLL_INTERVAL: ${WATCHTOWER_POLL_INTERVAL:-300}" in watchtower
    assert 'WATCHTOWER_CLEANUP: "true"' in watchtower
    assert "REPO_USER: ${GHCR_USERNAME:-}" in watchtower
    assert "REPO_PASS: ${GHCR_READ_TOKEN:-}" in watchtower
    assert "- /var/run/docker.sock:/var/run/docker.sock" in watchtower


def test_watchtower_uses_maintained_image_compatible_with_docker_engine_29():
    compose = _read(COMPOSE)
    watchtower = _compose_section(compose, "watchtower")

    # containrrr/watchtower:1.7.1 sends Docker API 1.25, which Docker Engine
    # 29+ rejects (minimum supported API is 1.40). The maintained fork
    # autonegotiates the API version (>= 1.43).
    assert "image: containrrr/watchtower" not in compose
    assert "image: nickfedor/watchtower:1.25.1" in watchtower


def test_watchtower_label_is_only_on_harpybot_services():
    compose = _read(COMPOSE)

    def label_lines(section: str) -> list[str]:
        return [
            line.strip()
            for line in section.splitlines()
            if line.strip().startswith("com.centurylinklabs.watchtower.enable:")
        ]

    for service in _GITHUB_SERVICES:
        assert label_lines(_compose_section(compose, service)) == [
            'com.centurylinklabs.watchtower.enable: "true"'
        ]

    for service in ("caddy", "watchtower"):
        assert label_lines(_compose_section(compose, service)) == []

    assert compose.count("com.centurylinklabs.watchtower.enable:") == len(_GITHUB_SERVICES)


def test_env_example_documents_release_and_watchtower_settings():
    env_example = _read(ENV_EXAMPLE)

    assert "HARPY_VERSION=latest" in env_example
    assert "WATCHTOWER_POLL_INTERVAL=300" in env_example
    assert "GHCR_USERNAME=leomachadop" in env_example
    # Public packages are the default: no token placeholder, Watchtower pulls anonymously.
    assert "\nGHCR_READ_TOKEN=\n" in env_example
    assert "read:packages" in env_example


def test_env_example_documents_multi_provider_settings():
    env_example = _read(ENV_EXAMPLE)

    assert "DEEPSEEK_API_KEY=replace-with-deepseek-api-key" in env_example
    assert "DEEPSEEK_BASE_URL=https://api.deepseek.com/v1" in env_example
    assert "LLM_MODEL=deepseek-flash" in env_example
    assert "\nXAI_API_KEY=\n" in env_example
    assert "XAI_BASE_URL=https://api.x.ai/v1" in env_example
    assert "LLM_FALLBACK_MODEL=grok-4.7" in env_example
    # Legacy OpenRouter settings stay documented as optional/backward compatible.
    assert "\nOPENROUTER_API_KEY=\n" in env_example
    assert "LLM_BASE_URL=https://openrouter.ai/api/v1" in env_example
    assert "anthropic/claude-sonnet-4.6" not in env_example
    assert "openrouter" in env_example.lower()


def test_compose_wires_deepseek_primary_and_xai_fallback_to_hermes_only():
    compose = _read(COMPOSE)
    hermes = _compose_section(compose, "hermes")
    worker = _compose_section(compose, "worker")

    assert "DEEPSEEK_API_KEY: ${DEEPSEEK_API_KEY:-}" in hermes
    assert "DEEPSEEK_BASE_URL: ${DEEPSEEK_BASE_URL:-https://api.deepseek.com/v1}" in hermes
    assert "XAI_API_KEY: ${XAI_API_KEY:-}" in hermes
    assert "XAI_BASE_URL: ${XAI_BASE_URL:-https://api.x.ai/v1}" in hermes
    assert "LLM_MODEL: ${LLM_MODEL:-deepseek-flash}" in hermes
    assert "LLM_FALLBACK_MODEL: ${LLM_FALLBACK_MODEL:-grok-4.7}" in hermes
    assert "OPENROUTER_API_KEY: ${OPENROUTER_API_KEY:-}" in hermes
    assert "LLM_BASE_URL: ${LLM_BASE_URL:-https://openrouter.ai/api/v1}" in hermes
    # Provider credentials never reach the worker; only Hermes talks to the LLM APIs.
    for key in ("DEEPSEEK_API_KEY", "XAI_API_KEY", "OPENROUTER_API_KEY", "LLM_MODEL"):
        assert key not in worker


def test_rollback_script_pins_version_and_recreates_services():
    script = _read(ROLLBACK_SCRIPT)

    assert "HARPY_VERSION" in script
    assert "[ValidatePattern('^v?\\d+\\.\\d+\\.\\d+$')]" in script
    assert '"compose"' in script
    assert '"pull"' in script
    assert '"up", "-d", "--force-recreate"' in script
    assert "+ $services" in script
    assert '"hermes", "hermes-dashboard", "worker"' in script
