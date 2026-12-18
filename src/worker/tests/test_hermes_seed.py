from __future__ import annotations

import importlib.util
import os
import stat
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SEED_DIR = REPO_ROOT / "docker" / "hermes" / "templates"
SEED_SCRIPT = REPO_ROOT / "docker" / "hermes" / "seed.py"


@pytest.fixture(scope="module")
def seed_module():
    spec = importlib.util.spec_from_file_location("harpy_hermes_seed", SEED_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _env(**overrides: str) -> dict[str, str]:
    env = {
        "OPENROUTER_API_KEY": "sk-or-test-openrouter-key",
        "LLM_MODEL": "anthropic/claude-sonnet-4.6",
        "LLM_BASE_URL": "https://openrouter.ai/api/v1",
        "HERMES_DEFAULT_API_KEY": "default-key-0123456789abcdef",
        "HERMES_ADMIN_API_KEY": "admin-key-0123456789abcdef",
        "HERMES_GUEST_API_KEY": "guest-key-0123456789abcdef",
        "HERMES_CASA_API_KEY": "casa-key-0123456789abcdef",
    }
    env.update(overrides)
    return env


def test_seed_writes_default_and_named_profiles(seed_module, tmp_path):
    written = seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)

    assert len(written) == 12
    for directory in (tmp_path, *(tmp_path / "profiles" / name for name in ("admin", "guest", "casa"))):
        for filename in (".env", "config.yaml", "SOUL.md"):
            assert (directory / filename).is_file()

    root_env = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "API_SERVER_ENABLED=true" in root_env
    assert "API_SERVER_HOST=0.0.0.0" in root_env
    assert "API_SERVER_PORT=8642" in root_env
    assert "API_SERVER_MODEL_NAME=hermes-agent" in root_env
    assert "API_SERVER_KEY=default-key-0123456789abcdef" in root_env
    assert "OPENROUTER_API_KEY=sk-or-test-openrouter-key" in root_env
    assert "OPENROUTER_BASE_URL=https://openrouter.ai/api/v1" in root_env
    assert "admin-key" not in root_env

    root_config = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert "multiplex_profiles: true" in root_config
    assert 'default: "anthropic/claude-sonnet-4.6"' in root_config
    assert 'base_url: "https://openrouter.ai/api/v1"' in root_config
    assert "__LLM_MODEL__" not in root_config
    assert "__LLM_BASE_URL__" not in root_config
    assert "gateway:\n  multiplex_profiles: true" in root_config


@pytest.mark.parametrize("profile", ["admin", "guest", "casa"])
def test_named_profiles_get_isolated_keys_and_shared_model(seed_module, tmp_path, profile):
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)
    profile_dir = tmp_path / "profiles" / profile
    profile_env = (profile_dir / ".env").read_text(encoding="utf-8")
    config = (profile_dir / "config.yaml").read_text(encoding="utf-8")

    assert f"API_SERVER_KEY={profile}-key-0123456789abcdef" in profile_env
    for other in {"admin", "guest", "casa", "default"} - {profile}:
        assert f"{other}-key" not in profile_env
    assert "OPENROUTER_API_KEY=sk-or-test-openrouter-key" in profile_env
    assert "OPENROUTER_BASE_URL=https://openrouter.ai/api/v1" in profile_env
    assert "API_SERVER_PORT" not in profile_env
    assert "API_SERVER_HOST" not in profile_env

    assert 'default: "anthropic/claude-sonnet-4.6"' in config
    assert 'base_url: "https://openrouter.ai/api/v1"' in config
    assert "api_server:\n    enabled: true" in config
    assert (profile_dir / "SOUL.md").read_text(encoding="utf-8").startswith("# HarpyBot")


def test_toolset_policies_per_profile(seed_module, tmp_path):
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)

    admin_config = (tmp_path / "profiles" / "admin" / "config.yaml").read_text(encoding="utf-8")
    assert "api_server: [hermes-api-server]" in admin_config
    assert "disabled_toolsets" not in admin_config
    assert "backend: local" in admin_config

    for profile in ("guest", "casa", "default"):
        directory = tmp_path if profile == "default" else tmp_path / "profiles" / profile
        config = (directory / "config.yaml").read_text(encoding="utf-8")
        assert "api_server: [web, memory, todo, skills" in config
        assert "cron: [web, memory, todo, skills" in config
        assert "disabled_toolsets:" in config
        for blocked in ("terminal", "file", "browser", "code_execution", "delegation", "session_search"):
            assert f"    - {blocked}\n" in config
        assert "hermes-api-server" not in config


def test_optional_web_keys_are_forwarded_only_when_set(seed_module, tmp_path):
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)
    assert "FIRECRAWL_API_KEY" not in (tmp_path / ".env").read_text(encoding="utf-8")

    seed_module.seed(
        _env(FIRECRAWL_API_KEY="fc-test", TAVILY_API_KEY="tv-test"),
        seed_dir=SEED_DIR,
        hermes_home=tmp_path,
    )
    for directory in (tmp_path, tmp_path / "profiles" / "admin"):
        env_text = (directory / ".env").read_text(encoding="utf-8")
        assert "FIRECRAWL_API_KEY=fc-test" in env_text
        assert "TAVILY_API_KEY=tv-test" in env_text


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes only")
def test_env_files_are_owner_only(seed_module, tmp_path):
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)

    for directory in (tmp_path, tmp_path / "profiles" / "admin"):
        assert stat.S_IMODE((directory / ".env").stat().st_mode) == 0o600
        assert stat.S_IMODE((directory / "config.yaml").stat().st_mode) == 0o640


def test_reseed_is_declarative_and_preserves_memory_and_state(seed_module, tmp_path):
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)
    memory = tmp_path / "profiles" / "admin" / "memories" / "MEMORY.md"
    memory.parent.mkdir(parents=True)
    memory.write_text("- owner likes coffee\n", encoding="utf-8")
    state_db = tmp_path / "profiles" / "casa" / "state.db"
    state_db.write_bytes(b"sqlite-placeholder")

    seed_module.seed(
        _env(LLM_MODEL="openai/gpt-5.2"), seed_dir=SEED_DIR, hermes_home=tmp_path
    )

    assert memory.read_text(encoding="utf-8") == "- owner likes coffee\n"
    assert state_db.read_bytes() == b"sqlite-placeholder"
    config = (tmp_path / "profiles" / "guest" / "config.yaml").read_text(encoding="utf-8")
    assert 'default: "openai/gpt-5.2"' in config
    assert "claude-sonnet-4.6" not in config


def test_render_config_quotes_values_safely(seed_module):
    rendered = seed_module.render_config(
        "a: __LLM_MODEL__\nb: __LLM_BASE_URL__\n",
        model='weird"model',
        base_url="https://example.test/v1",
    )
    assert rendered == 'a: "weird\\"model"\nb: "https://example.test/v1"\n'

    with pytest.raises(seed_module.SeedError, match="__LLM_MODEL__"):
        seed_module.render_config("no placeholders", model="m", base_url="https://x")


@pytest.mark.parametrize(
    ("overrides", "expected_var"),
    [
        ({"OPENROUTER_API_KEY": ""}, "OPENROUTER_API_KEY"),
        ({"LLM_MODEL": "  "}, "LLM_MODEL"),
        ({"HERMES_ADMIN_API_KEY": ""}, "HERMES_ADMIN_API_KEY"),
        ({"HERMES_DEFAULT_API_KEY": "short"}, "HERMES_DEFAULT_API_KEY"),
        ({"HERMES_CASA_API_KEY": "casa\ninjected=1"}, "HERMES_CASA_API_KEY"),
        ({"LLM_BASE_URL": "ftp://example.test"}, "LLM_BASE_URL"),
    ],
)
def test_invalid_env_fails_before_writing_anything(seed_module, tmp_path, overrides, expected_var):
    with pytest.raises(seed_module.SeedError) as excinfo:
        seed_module.seed(_env(**overrides), seed_dir=SEED_DIR, hermes_home=tmp_path)

    message = str(excinfo.value)
    assert expected_var in message
    assert "sk-or-test-openrouter-key" not in message
    assert list(tmp_path.iterdir()) == []


def test_missing_template_fails_before_writing(seed_module, tmp_path):
    with pytest.raises(seed_module.SeedError, match="missing seed template"):
        seed_module.seed(_env(), seed_dir=tmp_path / "nope", hermes_home=tmp_path / "home")
    assert not (tmp_path / "home").exists()


def test_main_reports_errors_without_secrets(seed_module, tmp_path, capsys):
    code = seed_module.main(
        ["--seed-dir", str(SEED_DIR), "--hermes-home", str(tmp_path)],
        env=_env(OPENROUTER_API_KEY=""),
    )
    assert code == 2
    captured = capsys.readouterr()
    assert "OPENROUTER_API_KEY" in captured.err
    assert "sk-or-test" not in captured.err
    assert list(tmp_path.iterdir()) == []

    code = seed_module.main(
        ["--seed-dir", str(SEED_DIR), "--hermes-home", str(tmp_path)], env=_env()
    )
    assert code == 0
    assert "seeded HarpyBot Hermes profiles (12 files)" in capsys.readouterr().out
