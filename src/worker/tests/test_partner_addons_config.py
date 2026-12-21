"""Regression checks for the partner profile, per-user workspaces and admin add-ons."""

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
ADMIN_SOUL = REPO_ROOT / "docker" / "hermes" / "templates" / "admin" / "SOUL.md"
PARTNER_SOUL = REPO_ROOT / "docker" / "hermes" / "templates" / "partner" / "SOUL.md"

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


def test_partner_profile_env_is_wired_to_hermes_and_worker_and_documented():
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


def test_worker_mounts_hermes_data_read_only_for_media():
    compose = _read(COMPOSE)
    worker = _compose_section(compose, "worker")

    # Hermes-generated media under /opt/data must be readable by the worker;
    # /workspaces is already mounted (read-write) above.
    assert "- hermes_data:/opt/data:ro" in worker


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
    for denied in (
        "VOLUMES",
        "SWARM",
        "SECRETS",
        "CONFIGS",
        "SERVICES",
        "TASKS",
        "NODES",
        "SYSTEM",
        "AUTH",
        "BUILD",
        "COMMIT",
        "PLUGINS",
    ):
        assert f'{denied}: "0"' in proxy, denied
    # Accidental docker build / buildx calls must be rejected by the proxy.
    assert 'BUILD: "0"' in proxy
    assert 'BUILD: "1"' not in proxy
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
    assert 'foreach ($dirName in @("state", "workspaces", "addons", "power"))' in install
    assert "workspaces/addons preserved" in install

    run_harpy = _read(RUN_HARPY)
    assert "Initialize-HostDataDirectories" in run_harpy
    assert '@("state", "workspaces", "addons", "power")' in run_harpy
    assert "Created host data directory" in run_harpy


def _normalized(path: Path) -> str:
    return " ".join(_read(path).split())


def test_admin_soul_prefers_prebuilt_images_and_forbids_unapproved_builds():
    soul = _normalized(ADMIN_SOUL)
    assert "Always prefer well-maintained prebuilt images" in soul
    assert "Never invoke `docker build` or `docker buildx`" in soul
    assert (
        "no suitable prebuilt image exists AND the owner explicitly approves "
        "building a custom image"
    ) in soul
    assert "BUILD=0" in soul
    assert "temporary builder" in soul
    assert "clean it up when the task is finished" in soul


def test_admin_soul_requires_zero_orphan_or_temporary_containers():
    soul = _normalized(ADMIN_SOUL)
    assert "ephemeral test, probe or inspection container MUST use `--rm`" in soul
    assert (
        "Before finishing any Docker task, check for and remove any exited or "
        "leftover temporary containers created during the session"
    ) in soul
    assert "never touching core `harpy-*` containers" in soul


def test_admin_soul_uses_compose_lifecycle_instead_of_raw_docker_rm():
    soul = _normalized(ADMIN_SOUL)
    assert "In unattended `api_server` turns Hermes blocks raw `docker rm`" in soul
    assert "`docker compose rm`" in soul
    assert "docker compose down --remove-orphans" in soul
    assert "docker compose up -d --force-recreate" in soul
    assert "docker compose up -d --remove-orphans" in soul
    assert "never use raw `docker rm`" in soul
    assert "never fall back to raw `docker rm`" in soul


def test_hermes_write_safe_root_allows_data_workspaces_and_addons():
    compose = _read(COMPOSE)
    hermes = _compose_section(compose, "hermes")
    line = 'HERMES_WRITE_SAFE_ROOT: "/opt/data:/workspaces:/addons"'
    assert line in hermes

    # Hermes parses HERMES_WRITE_SAFE_ROOT as an os.pathsep-separated list
    # (":" in the Linux container); only those three prefixes stay writable.
    value = line.split(":", 1)[1].strip().strip('"')
    roots = value.split(":")
    assert roots == ["/opt/data", "/workspaces", "/addons"]
    for forbidden in ("/", "/etc", "/state", "/var/run"):
        assert forbidden not in roots


def test_admin_soul_enforces_strict_addon_compose_standard():
    soul = _normalized(ADMIN_SOUL)
    for expected in (
        "`/addons/<name>/docker-compose.yml`",
        "explicit Compose project name",
        "explicit `container_name`",
        "`restart: unless-stopped`",
        "Store all persistent data strictly inside `/addons/<name>/`",
        "`json-file` driver",
        '`max-size: "10m"`',
        '`max-file: "3"`',
        "`mem_limit`",
        "`512m` to `1g`",
        "no host ports exposed by default",
        "`127.0.0.1:<port>`",
        "never bind `0.0.0.0`",
        "`harpy_addons` network",
    ):
        assert expected in soul, expected


def test_admin_soul_plans_new_addons_in_plain_portuguese_before_acting():
    soul = _normalized(ADMIN_SOUL)
    assert "natural, non-technical Brazilian Portuguese" in soul
    assert (
        "Before creating or starting a new add-on, present a short summary in "
        "plain Brazilian Portuguese"
    ) in soul
    for expected in (
        "the tool/image chosen",
        "prebuilt image or (exceptionally) a custom build",
        "approximate RAM and disk footprint",
        "data path inside `/addons/<name>/`",
        "Wait for explicit owner approval before creating or starting it",
    ):
        assert expected in soul, expected


def test_admin_soul_provisions_isolated_per_user_addons_and_notes_for_partner():
    soul = _normalized(ADMIN_SOUL)
    assert "separate per-user add-on instances" in soul
    assert "`/addons/whatsapp-primary/`" in soul
    assert "`/addons/whatsapp-partner/`" in soul
    assert "own container name, Compose project name, data directory and credentials" in soul
    assert "internal service URL" in soul
    assert (
        "inside the partner's workspace (or `/workspaces/shared/` if that is "
        "more appropriate)"
    ) in soul
    assert (
        "Never write or expose `primary` or `admin` credentials in the "
        "partner's workspace or files"
    ) in soul


def test_partner_soul_forbids_docker_and_only_allows_own_provisioned_addons():
    soul = _normalized(PARTNER_SOUL)
    lower = soul.lower()
    assert "Docker, container management and the `/addons/` directory are strictly forbidden" in soul
    assert "services whose name matches `*-partner` on the `harpy_addons` network" in soul
    assert "never access, query or use `*-primary` add-ons, `admin` add-ons" in soul
    assert "DOCKER_HOST" not in soul
    assert "docker compose" not in lower
    assert "docker build" not in lower
    assert "docker run" not in lower
    assert "harpy-hermes" not in soul
    assert "harpy_hermes_data" not in soul
