"""Regression checks for the local-only Caddy reverse proxy and dashboard service."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
_SECTION_END = re.compile(r"^(?:[a-z][a-z0-9_-]*:|  [a-z][a-z0-9_-]*:)\s*$")


def _read(name: str) -> str:
    return (REPO_ROOT / name).read_text(encoding="utf-8")


def _compose_section(compose: str, service: str) -> str:
    lines = compose.splitlines()
    start = lines.index(f"  {service}:")
    body: list[str] = []
    for line in lines[start + 1:]:
        if _SECTION_END.match(line):
            break
        body.append(line)
    return "\n".join(body)


def test_caddyfile_routes_local_dashboard_host_to_hermes_dashboard():
    caddyfile = _read("Caddyfile")

    assert "http://{$LOCAL_DASHBOARD_HOST:harpy.localhost} {" in caddyfile
    assert "reverse_proxy hermes-dashboard:9119" in caddyfile


def test_caddy_binds_localhost_port_80_only_and_depends_on_dashboard():
    compose = _read("docker-compose.yml")
    caddy = _compose_section(compose, "caddy")

    assert "image: caddy:2.11.9-alpine" in caddy
    assert "restart: unless-stopped" in caddy
    assert '- "127.0.0.1:80:80"' in caddy
    assert '- "./Caddyfile:/etc/caddy/Caddyfile:ro"' in caddy
    assert "LOCAL_DASHBOARD_HOST: ${LOCAL_DASHBOARD_HOST:-harpy.localhost}" in caddy
    assert "hermes-dashboard:" in caddy
    assert "condition: service_healthy" in caddy

    # Never expose port 80 on all interfaces (or publish a port for the dashboard).
    assert '"0.0.0.0:80:80"' not in compose
    assert '"80:80"' not in compose
    assert "0.0.0.0:80" not in compose


def test_dashboard_service_is_internal_and_requires_basic_auth():
    compose = _read("docker-compose.yml")
    dashboard = _compose_section(compose, "hermes-dashboard")

    assert 'command: ["dashboard", "--host", "0.0.0.0", "--port", "9119", "--no-open"]' in dashboard
    assert "HERMES_DASHBOARD_BASIC_AUTH_USERNAME" in dashboard
    assert "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD" in dashboard
    assert "HERMES_DASHBOARD_BASIC_AUTH_SECRET" in dashboard
    assert "HERMES_DASHBOARD_PUBLIC_URL: http://${LOCAL_DASHBOARD_HOST:-harpy.localhost}" in dashboard
    assert "GATEWAY_HEALTH_URL: http://hermes:8642" in dashboard
    assert "HARPY_SKIP_PROFILE_SEED" in dashboard
    assert "hermes_data:/opt/data" in dashboard
    assert 'expose:\n      - "9119"' in dashboard
    assert "ports:" not in dashboard


def test_env_example_documents_local_dashboard_settings():
    env_example = _read(".env.example")

    assert "LOCAL_DASHBOARD_HOST=harpy.localhost" in env_example
    assert "HERMES_DASHBOARD_BASIC_AUTH_USERNAME=" in env_example
    assert "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD=" in env_example
    assert "HERMES_DASHBOARD_BASIC_AUTH_SECRET=" in env_example


def test_seed_hook_honors_skip_flag_and_has_lf_endings():
    hook = _read("docker/hermes/50-harpy-profiles")

    assert "HARPY_SKIP_PROFILE_SEED" in hook
    assert "\r" not in hook


def test_worker_mcp_endpoint_is_internal_only():
    compose = _read("docker-compose.yml")
    worker = _compose_section(compose, "worker")

    assert 'expose:\n      - "8787"' in worker
    assert "ports:" not in worker
    # Never publish the MCP port on the host.
    assert "8787:8787" not in compose
    assert "0.0.0.0:8787" not in compose
