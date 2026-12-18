#!/usr/bin/env python3
"""Seed the Hermes data volume with HarpyBot's declarative profiles.

Runs inside the Hermes container at boot (from the 50-harpy-profiles s6
cont-init hook) before ``hermes gateway run`` starts. Every boot it rewrites
the managed files from the templates baked into the image:

    /opt/data/.env, config.yaml, SOUL.md                     (default profile)
    /opt/data/profiles/<admin|guest|casa>/.env, config.yaml, SOUL.md

Persistent state (memories/, sessions/, state.db, skills/, logs/, ...) is
never touched, so memory and sessions survive restarts and image upgrades.

Only the Python standard library is used (the script runs with the Python
shipped in the Hermes image). Error messages name environment variables or
paths only, never values.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Mapping

DEFAULT_HERMES_HOME = "/opt/data"
DEFAULT_SEED_DIR = "/opt/harpy/profiles"
DEFAULT_LLM_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_API_SERVER_PORT = "8642"
DEFAULT_MODEL_ALIAS = "hermes-agent"
MIN_API_KEY_LENGTH = 16

DEFAULT_PROFILE = "default"
NAMED_PROFILES: tuple[str, ...] = ("admin", "guest", "casa")
MANAGED_PROFILES: tuple[str, ...] = (DEFAULT_PROFILE,) + NAMED_PROFILES

PROFILE_KEY_ENV: dict[str, str] = {
    "default": "HERMES_DEFAULT_API_KEY",
    "admin": "HERMES_ADMIN_API_KEY",
    "guest": "HERMES_GUEST_API_KEY",
    "casa": "HERMES_CASA_API_KEY",
}
OPTIONAL_ENV_KEYS: tuple[str, ...] = ("FIRECRAWL_API_KEY", "TAVILY_API_KEY")

MODEL_PLACEHOLDER = "__LLM_MODEL__"
BASE_URL_PLACEHOLDER = "__LLM_BASE_URL__"


class SeedError(Exception):
    """Invalid seed input or template (message never contains a secret value)."""


def validate_env(env: Mapping[str, str]) -> dict[str, Any]:
    """Validate and collect the values needed to render every profile."""
    api_keys = {
        profile: _required_key(env, PROFILE_KEY_ENV[profile]) for profile in MANAGED_PROFILES
    }
    openrouter_key = _required_key(env, "OPENROUTER_API_KEY")
    model = _required_value(env, "LLM_MODEL")
    base_url = _optional_value(env, "LLM_BASE_URL") or DEFAULT_LLM_BASE_URL
    if not (base_url.startswith("https://") or base_url.startswith("http://")):
        raise SeedError("LLM_BASE_URL must start with http:// or https://")
    optional = {key: _optional_value(env, key) for key in OPTIONAL_ENV_KEYS}
    return {
        "api_keys": api_keys,
        "openrouter_key": openrouter_key,
        "model": model,
        "base_url": base_url,
        "optional": {key: value for key, value in optional.items() if value},
    }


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


def render_config(template: str, *, model: str, base_url: str) -> str:
    """Replace the model placeholders with YAML-safe double-quoted scalars."""
    for placeholder, name in (
        (MODEL_PLACEHOLDER, "LLM_MODEL"),
        (BASE_URL_PLACEHOLDER, "LLM_BASE_URL"),
    ):
        if placeholder not in template:
            raise SeedError(f"config template is missing the {placeholder} placeholder")
    rendered = template.replace(MODEL_PLACEHOLDER, json.dumps(model))
    return rendered.replace(BASE_URL_PLACEHOLDER, json.dumps(base_url))


def build_root_env(values: Mapping[str, Any]) -> str:
    lines = [
        "API_SERVER_ENABLED=true",
        f"API_SERVER_PORT={DEFAULT_API_SERVER_PORT}",
        "API_SERVER_HOST=0.0.0.0",
        f"API_SERVER_MODEL_NAME={DEFAULT_MODEL_ALIAS}",
        f"API_SERVER_KEY={values['api_keys'][DEFAULT_PROFILE]}",
        f"OPENROUTER_API_KEY={values['openrouter_key']}",
        f"OPENROUTER_BASE_URL={values['base_url']}",
    ]
    lines.extend(f"{key}={value}" for key, value in values["optional"].items())
    return "\n".join(lines) + "\n"


def build_profile_env(values: Mapping[str, Any], profile: str) -> str:
    lines = [
        "API_SERVER_ENABLED=true",
        f"API_SERVER_KEY={values['api_keys'][profile]}",
        f"OPENROUTER_API_KEY={values['openrouter_key']}",
        f"OPENROUTER_BASE_URL={values['base_url']}",
    ]
    lines.extend(f"{key}={value}" for key, value in values["optional"].items())
    return "\n".join(lines) + "\n"


def seed(
    env: Mapping[str, str],
    *,
    seed_dir: str | os.PathLike[str] = DEFAULT_SEED_DIR,
    hermes_home: str | os.PathLike[str] = DEFAULT_HERMES_HOME,
) -> list[Path]:
    """Write every managed profile file and return the written paths."""
    values = validate_env(env)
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

    for profile, profile_home in profile_homes:
        _ensure_dir(profile_home, owner)
        if profile != DEFAULT_PROFILE:
            _ensure_dir(profile_home.parent, owner)

        template_dir = templates / profile
        config_template = (template_dir / "config.yaml").read_text(encoding="utf-8")
        config_text = render_config(
            config_template, model=values["model"], base_url=values["base_url"]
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
    if path.is_dir():
        return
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
    args = parser.parse_args(argv)
    source = os.environ if env is None else env
    seed_dir = args.seed_dir or source.get("HARPY_SEED_DIR") or DEFAULT_SEED_DIR
    hermes_home = args.hermes_home or source.get("HERMES_HOME") or DEFAULT_HERMES_HOME
    try:
        written = seed(source, seed_dir=seed_dir, hermes_home=hermes_home)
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
