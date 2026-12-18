"""Regression checks for the dedicated profile, per-user workspaces and admin add-ons."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE = REPO_ROOT / "docker-compose.yml"
ENV_EXAMPLE = REPO_ROOT / ".env.example"
HERMES_DOCKERFILE = REPO_ROOT / "docker" / "hermes" / "Dockerfile"
ROOT_DOCKERIGNORE = REPO_ROOT / ".dockerignore"
HERMES_DOCKERIGNORE = REPO_ROOT / "docker" / "hermes" / ".dockerignore"
INSTALL_SCRIPT = REPO_ROOT / "install.ps1"
RUN_HARPY = REPO_ROOT / "scripts" / "windows" / "run-harpy.ps1"

_SECTION_END = re.compile(r"^(?:[a-z][a-z0-9_-]*:|  [a-z][a-z0-9_-]*:)\s*$")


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


def test_dedicated_profile_env_is_wired_to_hermes_and_worker_and_documented():
    compose = _read(COMPOSE)
    hermes = _compose_section(compose, "hermes")
    worker = _compose_section(compose, "worker")

    expected = "HERMES_PARTNER_API_KEY: ${HERMES_PARTNER_API_KEY:?set HERMES_PARTNER_API_KEY in .env}"
    assert expected in hermes
    assert expected in worker
    assert "HERMES_PARTNER_API_KEY=replace-with-a-48-char-hex-secret-partner" in _read(ENV_EXAMPLE)

    run_harpy = _read(RUN_HARPY)
    assert '"HERMES_PARTNER_API_KEY"' in run_harpy
    for key in ("DEFAULT", "ADMIN", "GUEST", "CASA", "PARTNER"):
        assert f'"HERMES_{key}_API_KEY"' in run_harpy


def test_compose_mounts_workspaces_in_hermes_and_worker_and_addons_in_hermes():
    compose = _read(COMPOSE)
    hermes = _compose_section(compose, "hermes")
    worker = _compose_section(compose, "worker")

    assert "- ./workspaces:/workspaces" in hermes
    assert "- ./workspaces:/workspaces" in worker
    assert "WORKSPACES_ROOT: /workspaces" in worker
    assert "- ./addons:/addons" in hermes
    assert "./addons:/addons" not in worker


def test_docker_proxy_is_internal_only_and_least_privilege():
    compose = _read(COMPOSE)
    proxy = _compose_section(compose, "docker-proxy")

    assert "image: tecnativa/docker-socket-proxy:v0.5.0" in proxy
    assert "tecnativa/docker-socket-proxy:latest" not in compose
    assert "restart: unless-stopped" in proxy
    # Never expose the Docker API proxy to the host or any interface.
    assert "ports:" not in proxy
    assert "expose:" not in proxy
    assert "- /var/run/docker.sock:/var/run/docker.sock:ro" in proxy
    assert "networks:\n      - harpy_internal" in proxy

    for enabled in (
        "CONTAINERS",
        "IMAGES",
        "NETWORKS",
        "POST",
        "EXEC",
        "INFO",
        "PING",
        "ALLOW_START",
        "ALLOW_STOP",
        "ALLOW_RESTARTS",
    ):
        assert f'{enabled}: "1"' in proxy, enabled
    for denied in ("VOLUMES", "SWARM", "SECRETS", "CONFIGS", "SERVICES", "TASKS", "NODES", "SYSTEM"):
        assert f'{denied}: "0"' in proxy, denied
    assert "watchtower.enable" not in proxy

    # Internal control network and shared add-ons bridge network are defined.
    networks_section = compose[compose.index("\nnetworks:\n") + 1:]
    assert re.search(r"^  harpy_internal:\n    name: harpy_internal\n    internal: true\s*$", networks_section, re.M)
    assert re.search(
        r"^  harpy_addons:\n    name: harpy_addons\n    driver: bridge\s*$",
        networks_section,
        re.M,
    )


def test_hermes_uses_docker_proxy_and_shared_addons_network():
    compose = _read(COMPOSE)
    hermes = _compose_section(compose, "hermes")

    assert "DOCKER_HOST: tcp://docker-proxy:2375" in hermes
    assert "docker-proxy:" in hermes
    assert "condition: service_started" in hermes
    networks_block = hermes[hermes.index("    networks:"):]
    network_lines = networks_block.splitlines()[:4]
    joined = "\n".join(network_lines)
    for network in ("default", "harpy_internal", "harpy_addons"):
        assert f"- {network}" in joined
    # The admin-owned add-ons mount never leaks into the worker.
    worker = _compose_section(compose, "worker")
    assert "/addons" not in worker
    assert "DOCKER_HOST" not in worker


def test_hermes_image_installs_docker_cli_and_compose_plugin():
    dockerfile = _read(HERMES_DOCKERFILE)

    assert "apt-get" in dockerfile
    assert "docker-cli" in dockerfile
    assert "docker-compose" in dockerfile
    assert "rm -rf /var/lib/apt/lists/*" in dockerfile
    # Existing image hygiene: only explicit runtime files are copied.
    assert "COPY . " not in dockerfile
    for line in dockerfile.splitlines():
        if line.strip().upper().startswith("ENV "):
            assert not re.search(
                r"(SECRET|TOKEN|PASSWORD|API_KEY|TELEGRAM|AWS_)", line, re.I
            ), line


def test_host_data_directories_are_ignored_and_protected_on_update():
    for path in (ROOT_DOCKERIGNORE, HERMES_DOCKERIGNORE):
        patterns = [
            line.strip()
            for line in _read(path).splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        assert "workspaces/" in patterns
        assert "addons/" in patterns

    gitignore = _read(REPO_ROOT / ".gitignore")
    assert "workspaces/*" in gitignore
    assert "!workspaces/.gitkeep" in gitignore
    assert "addons/*" in gitignore
    assert "!addons/.gitkeep" in gitignore
    assert (REPO_ROOT / "workspaces" / ".gitkeep").is_file()
    assert (REPO_ROOT / "addons" / ".gitkeep").is_file()

    install = _read(INSTALL_SCRIPT)
    assert 'if ($normalized -eq "workspaces" -or $normalized.StartsWith("workspaces\\")) { return $true }' in install
    assert 'if ($normalized -eq "addons" -or $normalized.StartsWith("addons\\")) { return $true }' in install
    assert 'foreach ($dirName in @("state", "workspaces", "addons"))' in install
    assert "workspaces/addons preserved" in install

    run_harpy = _read(RUN_HARPY)
    assert "Initialize-HostDataDirectories" in run_harpy
    assert '@("state", "workspaces", "addons")' in run_harpy
    assert "Created host data directory" in run_harpy
