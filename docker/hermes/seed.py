#!/usr/bin/env python3
"""Seed the Hermes data volume with HarpyBot's declarative profiles.

Runs inside the Hermes container at boot (from the 50-harpy-profiles s6
cont-init hook) before ``hermes gateway run`` starts. Every boot it rewrites
the managed files from the templates baked into the image:

    /opt/data/.env, config.yaml, SOUL.md                     (default profile)
    /opt/data/profiles/<admin|guest|casa|partner>/.env, config.yaml, SOUL.md

Persistent state (memories/, sessions/, state.db, skills/, logs/, ...) is
never touched, so memory and sessions survive restarts and image upgrades.

Cross-channel tools: every named profile (admin, guest, casa, partner) gets a
native ``mcp_servers.harpy_channels`` entry pointing at the worker's internal
MCP endpoint (``http://worker:8787/mcp``) with the profile's own API key as
bearer token, so the worker can authenticate the calling profile. Optional
extra MCP servers can be declared per profile in ``/addons/mcp-servers.json``
(or ``HARPY_MCP_CONFIG`` / ``--mcp-config``); by default none are registered.
The host ``default`` profile gets no MCP entries.

Model routing: DeepSeek is the primary provider (``deepseek-flash`` by
default) and xAI Grok (``grok-4.7`` by default) is the automatic fallback via
Hermes' native ``fallback_providers`` chain (triggered on rate limits, 5xx,
overload or connection errors). When ``XAI_API_KEY`` is empty the profile is
seeded with DeepSeek only (no fallback). Legacy OpenRouter installs keep
working: when ``DEEPSEEK_API_KEY`` is empty/placeholder and
``OPENROUTER_API_KEY`` is set, OpenRouter is selected as the primary provider
using ``LLM_MODEL`` / ``LLM_BASE_URL``.

Only the Python standard library is used (the script runs with the Python
shipped in the Hermes image). Error messages name environment variables or
paths only, never values.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

DEFAULT_HERMES_HOME = "/opt/data"
DEFAULT_SEED_DIR = "/opt/harpy/profiles"
DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_XAI_BASE_URL = "https://api.x.ai/v1"
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_DEEPSEEK_MODEL = "deepseek-flash"
DEFAULT_XAI_MODEL = "grok-4.7"
DEFAULT_API_SERVER_PORT = "8642"
DEFAULT_MODEL_ALIAS = "hermes-agent"
MIN_API_KEY_LENGTH = 16
# Native Hermes MCP server entry for the worker's cross-channel tools
# (ask_channel / dispatch_to_channel). Hermes connects over the compose network
# with the profile's own API key as the bearer token; protocol "legacy" selects
# the standard initialize handshake supported by the worker endpoint.
MCP_SERVER_NAME = "harpy_channels"
MCP_SERVER_URL = "http://worker:8787/mcp"
MCP_PROTOCOL = "legacy"
MCP_TRUST = "full"
MCP_TIMEOUT_SECONDS = 300
DEFAULT_MCP_CONFIG = "/addons/mcp-servers.json"
MCP_CONFIG_ENV = "HARPY_MCP_CONFIG"
MCP_VALID_PROTOCOLS: tuple[str, ...] = (
    "auto",
    "legacy",
    "handshake",
    "stateless",
    "modern",
    "2026-07-28",
)
MCP_VALID_TRUST: tuple[str, ...] = ("full", "untrusted")
MCP_MIN_TIMEOUT_SECONDS = 1
MCP_MAX_TIMEOUT_SECONDS = 600
_MCP_ALLOWED_ENTRY_KEYS: frozenset[str] = frozenset(
    {"enabled", "profiles", "url", "protocol", "trust", "timeout", "headers", "tools"}
)
_MCP_ALLOWED_TOOLS_KEYS: frozenset[str] = frozenset({"include", "exclude"})
_MCP_SERVER_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_MCP_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")
# Hermes parses HERMES_WRITE_SAFE_ROOT as an os.pathsep-separated list of
# directory prefixes (":" on Linux). Container paths only; the rest of the
# filesystem stays protected by Hermes' file safety checks.
WRITE_SAFE_ROOT = "/opt/data:/workspaces:/addons"

PRIMARY_PROVIDERS: tuple[str, ...] = ("deepseek", "openrouter", "xai")

DEFAULT_PROFILE = "default"
NAMED_PROFILES: tuple[str, ...] = ("admin", "guest", "casa", "partner")
MANAGED_PROFILES: tuple[str, ...] = (DEFAULT_PROFILE,) + NAMED_PROFILES

PROFILE_KEY_ENV: dict[str, str] = {
    "default": "HERMES_DEFAULT_API_KEY",
    "admin": "HERMES_ADMIN_API_KEY",
    "guest": "HERMES_GUEST_API_KEY",
    "casa": "HERMES_CASA_API_KEY",
    "partner": "HERMES_PARTNER_API_KEY",
}
OPTIONAL_ENV_KEYS: tuple[str, ...] = ("FIRECRAWL_API_KEY", "TAVILY_API_KEY")

PROVIDER_KEY_ENV: dict[str, str] = {
    "deepseek": "DEEPSEEK_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "xai": "XAI_API_KEY",
}
PROVIDER_BASE_URL_ENV: dict[str, str] = {
    "deepseek": "DEEPSEEK_BASE_URL",
    "openrouter": "LLM_BASE_URL",
    "xai": "XAI_BASE_URL",
}
PROVIDER_HERMES_BASE_URL_ENV: dict[str, str] = {
    "deepseek": "DEEPSEEK_BASE_URL",
    "openrouter": "OPENROUTER_BASE_URL",
    "xai": "XAI_BASE_URL",
}
PROVIDER_DEFAULT_BASE_URL: dict[str, str] = {
    "deepseek": DEFAULT_DEEPSEEK_BASE_URL,
    "openrouter": DEFAULT_OPENROUTER_BASE_URL,
    "xai": DEFAULT_XAI_BASE_URL,
}
PROVIDER_DEFAULT_MODEL: dict[str, str] = {
    "deepseek": DEFAULT_DEEPSEEK_MODEL,
    "openrouter": "",
    "xai": DEFAULT_XAI_MODEL,
}

PROVIDER_PLACEHOLDER = "__LLM_PROVIDER__"
MODEL_PLACEHOLDER = "__LLM_MODEL__"
BASE_URL_PLACEHOLDER = "__LLM_BASE_URL__"
FALLBACK_BLOCK_PLACEHOLDER = "__FALLBACK_BLOCK__"
MCP_BLOCK_PLACEHOLDER = "__MCP_BLOCK__"
COMPRESSION_BLOCK_PLACEHOLDER = "__COMPRESSION_BLOCK__"
BROWSER_BLOCK_PLACEHOLDER = "__BROWSER_BLOCK__"
# Hermes estimates context with chars//4 (real prompts run higher); 80000 triggered
# compaction loops, so keep the trigger at 120000 tokens.
DEFAULT_COMPRESSION_THRESHOLD_TOKENS = 120000
DEFAULT_PROACTIVE_PRUNE_TOKENS = 35000
BROWSER_CDP_URL_ENV = "HARPY_BROWSER_CDP_URL"
_BROWSER_CDP_URL_SCHEMES = ("http://", "https://", "ws://", "wss://")

# Values copied verbatim from .env.example are treated as unset so an existing
# install updated with newly appended template keys keeps working until the
# operator fills in the real key.
_PLACEHOLDER_RE = re.compile(r"(?i)replace[-_ ]?(?:with|me)|change[-_ ]?me|your[-_]")


class SeedError(Exception):
    """Invalid seed input or template (message never contains a secret value)."""


def validate_env(env: Mapping[str, str]) -> dict[str, Any]:
    """Validate and collect the values needed to render every profile."""
    api_keys = {
        profile: _required_key(env, PROFILE_KEY_ENV[profile]) for profile in MANAGED_PROFILES
    }

    provider_keys = {
        provider: _provider_key(env, PROVIDER_KEY_ENV[provider])
        for provider in PRIMARY_PROVIDERS
    }
    provider_base_urls = {
        provider: _optional_value(env, PROVIDER_BASE_URL_ENV[provider])
        for provider in PRIMARY_PROVIDERS
    }
    for provider, base_url in provider_base_urls.items():
        if base_url:
            _validate_base_url(base_url, PROVIDER_BASE_URL_ENV[provider])

    requested_provider = _optional_value(env, "LLM_PROVIDER").lower()
    if requested_provider:
        if requested_provider not in PRIMARY_PROVIDERS:
            raise SeedError("LLM_PROVIDER must be one of: deepseek, openrouter, xai")
        provider = requested_provider
        if not provider_keys[provider]:
            raise SeedError(
                f"missing required environment variable: {PROVIDER_KEY_ENV[provider]}"
            )
    elif provider_keys["deepseek"]:
        provider = "deepseek"
    elif provider_keys["openrouter"]:
        # Backward compatibility: existing installs that still set
        # OPENROUTER_API_KEY keep working without DEEPSEEK_API_KEY.
        provider = "openrouter"
    else:
        raise SeedError(
            "missing primary provider API key: set DEEPSEEK_API_KEY "
            "(or OPENROUTER_API_KEY for legacy OpenRouter)"
        )

    raw_model = _optional_value(env, "LLM_MODEL")
    if raw_model:
        model = raw_model
    elif PROVIDER_DEFAULT_MODEL[provider]:
        model = PROVIDER_DEFAULT_MODEL[provider]
    else:
        raise SeedError("missing required environment variable: LLM_MODEL")

    base_url = provider_base_urls[provider] or PROVIDER_DEFAULT_BASE_URL[provider]

    fallback: dict[str, str] | None = None
    if provider != "xai" and provider_keys["xai"]:
        fallback_model = _optional_value(env, "LLM_FALLBACK_MODEL") or DEFAULT_XAI_MODEL
        fallback_base_url = provider_base_urls["xai"] or DEFAULT_XAI_BASE_URL
        fallback = {
            "provider": "xai",
            "model": fallback_model,
            "base_url": fallback_base_url,
        }

    provider_credentials: dict[str, dict[str, str] | None] = {
        "deepseek": _credential_entry(
            provider_keys["deepseek"],
            provider_base_urls["deepseek"] or DEFAULT_DEEPSEEK_BASE_URL,
        ),
        "openrouter": _credential_entry(
            provider_keys["openrouter"],
            provider_base_urls["openrouter"] or DEFAULT_OPENROUTER_BASE_URL,
        ),
        "xai": _credential_entry(
            provider_keys["xai"],
            provider_base_urls["xai"] or DEFAULT_XAI_BASE_URL,
        ),
    }

    optional = {key: _optional_value(env, key) for key in OPTIONAL_ENV_KEYS}
    browser_cdp_url = _browser_cdp_url(env)
    return {
        "api_keys": api_keys,
        "provider": provider,
        "model": model,
        "base_url": base_url,
        "fallback": fallback,
        "provider_credentials": provider_credentials,
        "optional": {key: value for key, value in optional.items() if value},
        "browser_cdp_url": browser_cdp_url,
    }


def _browser_cdp_url(env: Mapping[str, str]) -> str:
    raw = _optional_value(env, BROWSER_CDP_URL_ENV)
    if not raw or _PLACEHOLDER_RE.search(raw):
        return ""
    if not raw.startswith(_BROWSER_CDP_URL_SCHEMES):
        raise SeedError(
            f"{BROWSER_CDP_URL_ENV} must start with http://, https://, ws:// or wss://"
        )
    return raw


def _credential_entry(api_key: str, base_url: str) -> dict[str, str] | None:
    if not api_key:
        return None
    return {"api_key": api_key, "base_url": base_url}


def _clean(env: Mapping[str, str], name: str) -> str:
    return (env.get(name) or "").strip()


def _required_value(env: Mapping[str, str], name: str) -> str:
    value = _clean(env, name)
    if not value:
        raise SeedError(f"missing required environment variable: {name}")
    if any(ch in value for ch in ("\n", "\r", "\x00")):
        raise SeedError(f"{name} must be a single line")
    return value


def _required_key(env: Mapping[str, str], name: str) -> str:
    value = _required_value(env, name)
    if len(value) < MIN_API_KEY_LENGTH:
        raise SeedError(
            f"{name} must be at least {MIN_API_KEY_LENGTH} characters "
            "(Hermes API_SERVER_KEY minimum)"
        )
    return value


def _optional_value(env: Mapping[str, str], name: str) -> str:
    value = _clean(env, name)
    if any(ch in value for ch in ("\n", "\r", "\x00")):
        raise SeedError(f"{name} must be a single line")
    return value


def _provider_key(env: Mapping[str, str], name: str) -> str:
    value = _optional_value(env, name)
    if not value or _PLACEHOLDER_RE.search(value):
        return ""
    return value


def _validate_base_url(base_url: str, name: str) -> None:
    if not (base_url.startswith("https://") or base_url.startswith("http://")):
        raise SeedError(f"{name} must start with http:// or https://")


def render_config(
    template: str,
    *,
    provider: str,
    model: str,
    base_url: str,
    fallback: Mapping[str, str] | None = None,
    mcp_block: str = "",
    compression_block: str | None = None,
    browser_block: str = "",
) -> str:
    """Replace the model placeholders with YAML-safe double-quoted scalars."""
    for placeholder in (
        PROVIDER_PLACEHOLDER,
        MODEL_PLACEHOLDER,
        BASE_URL_PLACEHOLDER,
        FALLBACK_BLOCK_PLACEHOLDER,
        COMPRESSION_BLOCK_PLACEHOLDER,
    ):
        if placeholder not in template:
            raise SeedError(f"config template is missing the {placeholder} placeholder")
    rendered = template.replace(PROVIDER_PLACEHOLDER, json.dumps(provider))
    rendered = rendered.replace(MODEL_PLACEHOLDER, json.dumps(model))
    rendered = rendered.replace(BASE_URL_PLACEHOLDER, json.dumps(base_url))
    fallback_block = _render_fallback_block(fallback)
    # The placeholders occupy their own lines in the templates; consume that
    # line (plus its newline) so no stray blank/placeholder line remains when
    # a block is disabled.
    rendered = _replace_placeholder_line(
        rendered, FALLBACK_BLOCK_PLACEHOLDER, fallback_block
    )
    if MCP_BLOCK_PLACEHOLDER in rendered:
        rendered = _replace_placeholder_line(rendered, MCP_BLOCK_PLACEHOLDER, mcp_block)
    if BROWSER_BLOCK_PLACEHOLDER in rendered:
        rendered = _replace_placeholder_line(rendered, BROWSER_BLOCK_PLACEHOLDER, browser_block)
    rendered = _replace_placeholder_line(
        rendered,
        COMPRESSION_BLOCK_PLACEHOLDER,
        _render_compression_block() if compression_block is None else compression_block,
    )
    return rendered


def _replace_placeholder_line(rendered: str, placeholder: str, block: str) -> str:
    pattern = re.compile(re.escape(placeholder) + r"[ \t]*\r?\n")
    if pattern.search(rendered):
        return pattern.sub(lambda _match: block, rendered, count=1)
    return rendered.replace(placeholder, block.rstrip("\n"))


def _validate_single_line_str(value: Any, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise SeedError(f"{label} must be a string")
    if any(ch in value for ch in ("\n", "\r", "\x00")):
        raise SeedError(f"{label} must be a single line")
    if not allow_empty and not value.strip():
        raise SeedError(f"{label} must not be empty")
    return value


def _validate_mcp_url(value: Any, label: str) -> str:
    url = _validate_single_line_str(value, label).strip()
    if any(ch.isspace() for ch in url):
        raise SeedError(f"{label} must not contain whitespace")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise SeedError(f"{label} must be a valid http:// or https:// URL")
    return url


def _validate_tool_patterns(value: Any, label: str) -> list[str]:
    if not isinstance(value, list):
        raise SeedError(f"{label} must be a list of tool name patterns")
    patterns: list[str] = []
    for idx, item in enumerate(value):
        pattern = _validate_single_line_str(item, f"{label}[{idx}]").strip()
        patterns.append(pattern)
    return patterns


def load_extra_mcp_servers(
    mcp_config: str | os.PathLike[str] | None,
) -> dict[str, dict[str, Any]]:
    """Load and strictly validate optional extra MCP servers from JSON.

    Returns an empty mapping when ``mcp_config`` is unset or does not exist.
    Error messages name config paths and field names only, never header values.
    """
    if not mcp_config:
        return {}
    path = Path(mcp_config)
    if not path.exists():
        return {}
    if not path.is_file():
        raise SeedError(f"MCP config path is not a regular file: {path}")
    try:
        raw_text = path.read_text(encoding="utf-8")
        raw = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise SeedError(f"invalid JSON in MCP config {path}: line {exc.lineno}") from exc

    if not isinstance(raw, dict):
        raise SeedError(f"MCP config {path} must be a JSON object")
    unknown_top = sorted(set(raw.keys()) - {"servers"})
    if unknown_top:
        raise SeedError(
            f"MCP config {path} contains unknown top-level key(s): {', '.join(unknown_top)}"
        )
    raw_servers = raw.get("servers", {})
    if not isinstance(raw_servers, dict):
        raise SeedError(f"MCP config {path}: 'servers' must be a JSON object")

    validated: dict[str, dict[str, Any]] = {}
    for name, entry in raw_servers.items():
        if not isinstance(name, str) or not _MCP_SERVER_NAME_RE.match(name):
            raise SeedError(
                "MCP config server name must match ^[a-z][a-z0-9_-]{0,63}$"
            )
        if name == MCP_SERVER_NAME:
            raise SeedError(
                f"MCP config cannot override built-in server '{MCP_SERVER_NAME}'"
            )
        prefix = f"MCP server '{name}'"
        if not isinstance(entry, dict):
            raise SeedError(f"{prefix} must be a JSON object")
        unknown_keys = sorted(set(entry.keys()) - _MCP_ALLOWED_ENTRY_KEYS)
        if unknown_keys:
            raise SeedError(
                f"{prefix} contains unknown key(s): {', '.join(unknown_keys)}"
            )

        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool):
            raise SeedError(f"{prefix}.enabled must be a boolean")

        raw_profiles = entry.get("profiles")
        if not isinstance(raw_profiles, list) or not raw_profiles:
            raise SeedError(
                f"{prefix}.profiles must be a non-empty list of named profiles"
            )
        profiles: list[str] = []
        seen_profiles: set[str] = set()
        for item in raw_profiles:
            if not isinstance(item, str) or item not in NAMED_PROFILES:
                raise SeedError(
                    f"{prefix}.profiles entries must be one of: "
                    f"{', '.join(NAMED_PROFILES)}"
                )
            if item in seen_profiles:
                raise SeedError(f"{prefix}.profiles contains duplicate profile '{item}'")
            seen_profiles.add(item)
            profiles.append(item)

        if "url" not in entry:
            raise SeedError(f"{prefix}.url is required")
        url = _validate_mcp_url(entry["url"], f"{prefix}.url")

        server: dict[str, Any] = {
            "enabled": enabled,
            "profiles": tuple(profiles),
            "url": url,
        }

        if "protocol" in entry:
            protocol = entry["protocol"]
            if not isinstance(protocol, str) or protocol not in MCP_VALID_PROTOCOLS:
                raise SeedError(
                    f"{prefix}.protocol must be one of: {', '.join(MCP_VALID_PROTOCOLS)}"
                )
            server["protocol"] = protocol

        if "trust" in entry:
            trust = entry["trust"]
            if not isinstance(trust, str) or trust not in MCP_VALID_TRUST:
                raise SeedError(
                    f"{prefix}.trust must be one of: {', '.join(MCP_VALID_TRUST)}"
                )
            server["trust"] = trust

        if "timeout" in entry:
            timeout = entry["timeout"]
            if (
                isinstance(timeout, bool)
                or not isinstance(timeout, int)
                or not (MCP_MIN_TIMEOUT_SECONDS <= timeout <= MCP_MAX_TIMEOUT_SECONDS)
            ):
                raise SeedError(
                    f"{prefix}.timeout must be an integer between "
                    f"{MCP_MIN_TIMEOUT_SECONDS} and {MCP_MAX_TIMEOUT_SECONDS}"
                )
            server["timeout"] = timeout

        if "headers" in entry:
            raw_headers = entry["headers"]
            if not isinstance(raw_headers, dict):
                raise SeedError(f"{prefix}.headers must be a JSON object")
            headers: dict[str, str] = {}
            for h_name, h_val in raw_headers.items():
                if not isinstance(h_name, str) or not _MCP_HEADER_NAME_RE.match(h_name):
                    raise SeedError(f"{prefix}.headers contains an invalid header name")
                headers[h_name] = _validate_single_line_str(
                    h_val, f"{prefix}.headers.{h_name}"
                )
            if headers:
                server["headers"] = headers

        if "tools" in entry:
            raw_tools = entry["tools"]
            if not isinstance(raw_tools, dict):
                raise SeedError(f"{prefix}.tools must be a JSON object")
            unknown_tools = sorted(set(raw_tools.keys()) - _MCP_ALLOWED_TOOLS_KEYS)
            if unknown_tools:
                raise SeedError(
                    f"{prefix}.tools contains unknown key(s): {', '.join(unknown_tools)}"
                )
            tools_filter: dict[str, list[str]] = {}
            if "include" in raw_tools:
                tools_filter["include"] = _validate_tool_patterns(
                    raw_tools["include"], f"{prefix}.tools.include"
                )
            if "exclude" in raw_tools:
                tools_filter["exclude"] = _validate_tool_patterns(
                    raw_tools["exclude"], f"{prefix}.tools.exclude"
                )
            if tools_filter:
                server["tools"] = tools_filter

        validated[name] = server

    return validated


def _render_mcp_block(
    values: Mapping[str, Any],
    profile: str,
    extra_servers: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    """Render the native ``mcp_servers`` block for a named profile (empty for default)."""
    if profile == DEFAULT_PROFILE:
        return ""
    api_key = values["api_keys"][profile]
    lines = [
        "mcp_servers:",
        f"  {MCP_SERVER_NAME}:",
        f"    url: {json.dumps(MCP_SERVER_URL)}",
        f"    protocol: {json.dumps(MCP_PROTOCOL)}",
        f"    trust: {json.dumps(MCP_TRUST)}",
        f"    timeout: {MCP_TIMEOUT_SECONDS}",
        "    headers:",
        f"      Authorization: {json.dumps(f'Bearer {api_key}')}",
    ]
    for name in sorted(extra_servers or {}):
        server = (extra_servers or {})[name]
        if not server.get("enabled", True):
            continue
        if profile not in server.get("profiles", ()):
            continue
        lines.append(f"  {name}:")
        lines.append(f"    url: {json.dumps(server['url'])}")
        if "protocol" in server:
            lines.append(f"    protocol: {json.dumps(server['protocol'])}")
        if "trust" in server:
            lines.append(f"    trust: {json.dumps(server['trust'])}")
        if "timeout" in server:
            lines.append(f"    timeout: {server['timeout']}")
        headers = server.get("headers")
        if headers:
            lines.append("    headers:")
            for h_name in sorted(headers):
                lines.append(f"      {h_name}: {json.dumps(headers[h_name])}")
        tools = server.get("tools")
        if tools:
            lines.append("    tools:")
            for key in ("include", "exclude"):
                if key in tools:
                    patterns = tools[key]
                    if not patterns:
                        lines.append(f"      {key}: []")
                    else:
                        lines.append(f"      {key}:")
                        for pattern in patterns:
                            lines.append(f"        - {json.dumps(pattern)}")
    return "\n".join(lines) + "\n\n"


def _render_fallback_block(fallback: Mapping[str, str] | None) -> str:
    if not fallback:
        return ""
    lines = [
        "fallback_providers:",
        f"  - provider: {json.dumps(fallback['provider'])}",
        f"    model: {json.dumps(fallback['model'])}",
        f"    base_url: {json.dumps(fallback['base_url'])}",
    ]
    return "\n".join(lines) + "\n\n"


def _render_compression_block(
    threshold_tokens: int = DEFAULT_COMPRESSION_THRESHOLD_TOKENS,
    proactive_prune_tokens: int = DEFAULT_PROACTIVE_PRUNE_TOKENS,
) -> str:
    """Render the managed compression defaults for every profile config."""
    return (
        "compression:\n"
        f"  threshold_tokens: {threshold_tokens}\n"
        f"  proactive_prune_tokens: {proactive_prune_tokens}\n"
    )


def _render_browser_block(browser_cdp_url: str) -> str:
    if not browser_cdp_url:
        return ""
    return f"browser:\n  cdp_url: {json.dumps(browser_cdp_url)}\n\n"


def _provider_env_lines(values: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    credentials = values["provider_credentials"]
    for provider in PRIMARY_PROVIDERS:
        entry = credentials.get(provider)
        if not entry:
            continue
        lines.append(f"{PROVIDER_KEY_ENV[provider]}={entry['api_key']}")
        lines.append(
            f"{PROVIDER_HERMES_BASE_URL_ENV[provider]}={entry['base_url']}"
        )
    return lines


def build_root_env(values: Mapping[str, Any]) -> str:
    lines = [
        "API_SERVER_ENABLED=true",
        f"API_SERVER_PORT={DEFAULT_API_SERVER_PORT}",
        "API_SERVER_HOST=0.0.0.0",
        f"API_SERVER_MODEL_NAME={DEFAULT_MODEL_ALIAS}",
        f"API_SERVER_KEY={values['api_keys'][DEFAULT_PROFILE]}",
        f"HERMES_WRITE_SAFE_ROOT={WRITE_SAFE_ROOT}",
    ]
    lines.extend(_provider_env_lines(values))
    lines.extend(f"{key}={value}" for key, value in values["optional"].items())
    return "\n".join(lines) + "\n"


def build_profile_env(values: Mapping[str, Any], profile: str) -> str:
    lines = [
        "API_SERVER_ENABLED=true",
        f"API_SERVER_KEY={values['api_keys'][profile]}",
        f"HERMES_WRITE_SAFE_ROOT={WRITE_SAFE_ROOT}",
    ]
    lines.extend(_provider_env_lines(values))
    lines.extend(f"{key}={value}" for key, value in values["optional"].items())
    return "\n".join(lines) + "\n"


def seed(
    env: Mapping[str, str],
    *,
    seed_dir: str | os.PathLike[str] = DEFAULT_SEED_DIR,
    hermes_home: str | os.PathLike[str] = DEFAULT_HERMES_HOME,
    mcp_config: str | os.PathLike[str] | None = DEFAULT_MCP_CONFIG,
) -> list[Path]:
    """Write every managed profile file and return the written paths."""
    values = validate_env(env)
    extra_mcp_servers = load_extra_mcp_servers(mcp_config)
    templates = Path(seed_dir)
    home = Path(hermes_home)

    # Fail before writing anything if a template is missing.
    for profile in MANAGED_PROFILES:
        for filename in ("config.yaml", "SOUL.md"):
            if not (templates / profile / filename).is_file():
                raise SeedError(f"missing seed template: {profile}/{filename}")

    owner = _hermes_owner()
    written: list[Path] = []

    profile_homes: list[tuple[str, Path]] = [(DEFAULT_PROFILE, home)]
    for profile in NAMED_PROFILES:
        profile_homes.append((profile, home / "profiles" / profile))

    _ensure_dir(home, owner)
    _ensure_dir(home / "profiles", owner)
    for _profile, profile_home in profile_homes[1:]:
        _ensure_dir(profile_home, owner)

    for profile, profile_home in profile_homes:
        template_dir = templates / profile
        config_template = (template_dir / "config.yaml").read_text(encoding="utf-8")
        config_text = render_config(
            config_template,
            provider=values["provider"],
            model=values["model"],
            base_url=values["base_url"],
            fallback=values["fallback"],
            mcp_block=_render_mcp_block(values, profile, extra_servers=extra_mcp_servers),
            browser_block=_render_browser_block(values["browser_cdp_url"]),
        )
        soul_text = (template_dir / "SOUL.md").read_text(encoding="utf-8")
        env_text = (
            build_root_env(values)
            if profile == DEFAULT_PROFILE
            else build_profile_env(values, profile)
        )

        written.append(_write(profile_home / ".env", env_text, 0o600, owner))
        written.append(_write(profile_home / "config.yaml", config_text, 0o640, owner))
        written.append(_write(profile_home / "SOUL.md", soul_text, 0o640, owner))

    return written


def _hermes_owner() -> tuple[int, int] | None:
    """Resolve the hermes runtime user when running as root on POSIX."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return None
    try:
        import pwd

        entry = pwd.getpwnam("hermes")
    except (ImportError, KeyError):
        return None
    return entry.pw_uid, entry.pw_gid


def _chown(path: Path, owner: tuple[int, int] | None) -> None:
    if owner is None or not hasattr(os, "chown"):
        return
    try:
        os.chown(path, owner[0], owner[1])
    except OSError:
        # Directory may already be owned correctly; file writes still succeed.
        pass


def _ensure_dir(path: Path, owner: tuple[int, int] | None) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _chown(path, owner)


def _write(path: Path, content: str, mode: int, owner: tuple[int, int] | None) -> Path:
    tmp = path.with_name(path.name + ".harpy-tmp")
    tmp.write_text(content, encoding="utf-8")
    os.chmod(tmp, mode)
    _chown(tmp, owner)
    os.replace(tmp, path)
    return path


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seed HarpyBot Hermes profiles")
    parser.add_argument("--seed-dir", default=None)
    parser.add_argument("--hermes-home", default=None)
    parser.add_argument("--mcp-config", default=None)
    args = parser.parse_args(argv)
    source = os.environ if env is None else env
    seed_dir = args.seed_dir or source.get("HARPY_SEED_DIR") or DEFAULT_SEED_DIR
    hermes_home = args.hermes_home or source.get("HERMES_HOME") or DEFAULT_HERMES_HOME
    mcp_config = args.mcp_config or source.get(MCP_CONFIG_ENV) or DEFAULT_MCP_CONFIG
    try:
        written = seed(
            source,
            seed_dir=seed_dir,
            hermes_home=hermes_home,
            mcp_config=mcp_config,
        )
    except SeedError as exc:
        print(f"seed error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"seed error: {type(exc).__name__}: {exc.strerror or 'io error'}", file=sys.stderr)
        return 1
    print(f"seeded HarpyBot Hermes profiles ({len(written)} files) in {hermes_home}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
