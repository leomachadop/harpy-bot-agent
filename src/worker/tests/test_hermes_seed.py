from __future__ import annotations

import importlib.util
import os
import stat
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SEED_DIR = REPO_ROOT / "docker" / "hermes" / "templates"
SEED_SCRIPT = REPO_ROOT / "docker" / "hermes" / "seed.py"
PROFILES = ("default", "admin", "guest", "casa", "partner")


@pytest.fixture(scope="module")
def seed_module():
    spec = importlib.util.spec_from_file_location("harpy_hermes_seed", SEED_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _env(**overrides: str) -> dict[str, str]:
    env = {
        "DEEPSEEK_API_KEY": "sk-deepseek-test-key",
        "DEEPSEEK_BASE_URL": "https://api.deepseek.com/v1",
        "LLM_MODEL": "deepseek-flash",
        "XAI_API_KEY": "xai-test-key",
        "XAI_BASE_URL": "https://api.x.ai/v1",
        "LLM_FALLBACK_MODEL": "grok-4.7",
        "HERMES_DEFAULT_API_KEY": "default-key-0123456789abcdef",
        "HERMES_ADMIN_API_KEY": "admin-key-0123456789abcdef",
        "HERMES_GUEST_API_KEY": "guest-key-0123456789abcdef",
        "HERMES_CASA_API_KEY": "casa-key-0123456789abcdef",
        "HERMES_PARTNER_API_KEY": "partner-key-0123456789abcdef",
    }
    env.update(overrides)
    return env


def _legacy_openrouter_env(**overrides: str) -> dict[str, str]:
    env = {
        "OPENROUTER_API_KEY": "sk-or-test-openrouter-key",
        "LLM_MODEL": "anthropic/claude-sonnet-4.6",
        "LLM_BASE_URL": "https://openrouter.ai/api/v1",
        "HERMES_DEFAULT_API_KEY": "default-key-0123456789abcdef",
        "HERMES_ADMIN_API_KEY": "admin-key-0123456789abcdef",
        "HERMES_GUEST_API_KEY": "guest-key-0123456789abcdef",
        "HERMES_CASA_API_KEY": "casa-key-0123456789abcdef",
        "HERMES_PARTNER_API_KEY": "partner-key-0123456789abcdef",
    }
    env.update(overrides)
    return env


def _profile_dir(home: Path, profile: str) -> Path:
    return home if profile == "default" else home / "profiles" / profile


def test_seed_writes_default_and_named_profiles_with_deepseek_and_grok(seed_module, tmp_path):
    written = seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)

    assert len(written) == 15
    for profile in PROFILES:
        directory = _profile_dir(tmp_path, profile)
        for filename in (".env", "config.yaml", "SOUL.md"):
            assert (directory / filename).is_file()

    root_env = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "API_SERVER_ENABLED=true" in root_env
    assert "API_SERVER_HOST=0.0.0.0" in root_env
    assert "API_SERVER_PORT=8642" in root_env
    assert "API_SERVER_MODEL_NAME=hermes-agent" in root_env
    assert "API_SERVER_KEY=default-key-0123456789abcdef" in root_env
    assert "DEEPSEEK_API_KEY=sk-deepseek-test-key" in root_env
    assert "DEEPSEEK_BASE_URL=https://api.deepseek.com/v1" in root_env
    assert "XAI_API_KEY=xai-test-key" in root_env
    assert "XAI_BASE_URL=https://api.x.ai/v1" in root_env
    assert "OPENROUTER_API_KEY" not in root_env
    assert "admin-key" not in root_env

    root_config = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert "multiplex_profiles: true" in root_config
    assert 'provider: "deepseek"' in root_config
    assert 'default: "deepseek-flash"' in root_config
    assert 'base_url: "https://api.deepseek.com/v1"' in root_config
    assert "fallback_providers:" in root_config
    assert '  - provider: "xai"' in root_config
    assert '    model: "grok-4.7"' in root_config
    assert '    base_url: "https://api.x.ai/v1"' in root_config
    assert "__LLM_PROVIDER__" not in root_config
    assert "__LLM_MODEL__" not in root_config
    assert "__LLM_BASE_URL__" not in root_config
    assert "__FALLBACK_BLOCK__" not in root_config
    assert "gateway:\n  multiplex_profiles: true" in root_config


@pytest.mark.parametrize("profile", ["admin", "guest", "casa", "partner"])
def test_named_profiles_get_isolated_keys_and_shared_provider_config(
    seed_module, tmp_path, profile
):
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)
    profile_dir = tmp_path / "profiles" / profile
    profile_env = (profile_dir / ".env").read_text(encoding="utf-8")
    config = (profile_dir / "config.yaml").read_text(encoding="utf-8")

    assert f"API_SERVER_KEY={profile}-key-0123456789abcdef" in profile_env
    for other in {"admin", "guest", "casa", "partner", "default"} - {profile}:
        assert f"{other}-key" not in profile_env
    assert "DEEPSEEK_API_KEY=sk-deepseek-test-key" in profile_env
    assert "DEEPSEEK_BASE_URL=https://api.deepseek.com/v1" in profile_env
    assert "XAI_API_KEY=xai-test-key" in profile_env
    assert "XAI_BASE_URL=https://api.x.ai/v1" in profile_env
    assert "API_SERVER_PORT" not in profile_env
    assert "API_SERVER_HOST" not in profile_env

    assert 'provider: "deepseek"' in config
    assert 'default: "deepseek-flash"' in config
    assert 'base_url: "https://api.deepseek.com/v1"' in config
    assert "fallback_providers:" in config
    assert '  - provider: "xai"' in config
    assert '    model: "grok-4.7"' in config
    assert '    base_url: "https://api.x.ai/v1"' in config
    assert "api_server:\n    enabled: true" in config
    assert (profile_dir / "SOUL.md").read_text(encoding="utf-8").startswith("# HarpyBot")


def test_all_profiles_share_primary_and_fallback_config(seed_module, tmp_path):
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)
    configs = {
        profile: (_profile_dir(tmp_path, profile) / "config.yaml").read_text(encoding="utf-8")
        for profile in PROFILES
    }
    for config in configs.values():
        assert 'provider: "deepseek"' in config
        assert 'default: "deepseek-flash"' in config
        assert '  - provider: "xai"' in config
        assert '    model: "grok-4.7"' in config


def test_seed_without_xai_key_runs_deepseek_only_without_fallback(seed_module, tmp_path):
    seed_module.seed(
        _env(XAI_API_KEY="", LLM_FALLBACK_MODEL=""),
        seed_dir=SEED_DIR,
        hermes_home=tmp_path,
    )

    for profile in PROFILES:
        directory = _profile_dir(tmp_path, profile)
        env_text = (directory / ".env").read_text(encoding="utf-8")
        config = (directory / "config.yaml").read_text(encoding="utf-8")
        assert "DEEPSEEK_API_KEY=sk-deepseek-test-key" in env_text
        assert "XAI_API_KEY" not in env_text
        assert "XAI_BASE_URL" not in env_text
        assert 'provider: "deepseek"' in config
        assert 'default: "deepseek-flash"' in config
        assert "fallback_providers" not in config
        assert "grok-4.7" not in config
        assert "__FALLBACK_BLOCK__" not in config


def test_placeholder_provider_keys_are_treated_as_unset(seed_module, tmp_path):
    # Fresh v1.2 installs / legacy .env updated by run-harpy.ps1 may still
    # hold the .env.example placeholders.
    seed_module.seed(
        _legacy_openrouter_env(
            DEEPSEEK_API_KEY="replace-with-deepseek-api-key",
            XAI_API_KEY="replace-with-xai",
            LLM_FALLBACK_MODEL="grok-4.7",
        ),
        seed_dir=SEED_DIR,
        hermes_home=tmp_path,
    )

    config = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert 'provider: "openrouter"' in config
    assert 'default: "anthropic/claude-sonnet-4.6"' in config
    assert 'base_url: "https://openrouter.ai/api/v1"' in config
    assert "fallback_providers" not in config
    assert "DEEPSEEK_API_KEY" not in env_text
    assert "XAI_API_KEY" not in env_text
    assert "OPENROUTER_API_KEY=sk-or-test-openrouter-key" in env_text
    assert "OPENROUTER_BASE_URL=https://openrouter.ai/api/v1" in env_text


def test_legacy_openrouter_env_is_backward_compatible(seed_module, tmp_path):
    seed_module.seed(_legacy_openrouter_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)

    for profile in PROFILES:
        directory = _profile_dir(tmp_path, profile)
        env_text = (directory / ".env").read_text(encoding="utf-8")
        config = (directory / "config.yaml").read_text(encoding="utf-8")
        assert "OPENROUTER_API_KEY=sk-or-test-openrouter-key" in env_text
        assert "OPENROUTER_BASE_URL=https://openrouter.ai/api/v1" in env_text
        assert 'provider: "openrouter"' in config
        assert 'default: "anthropic/claude-sonnet-4.6"' in config
        assert 'base_url: "https://openrouter.ai/api/v1"' in config
        assert "fallback_providers" not in config


def test_openrouter_key_is_kept_alongside_deepseek_for_backward_compat(
    seed_module, tmp_path
):
    seed_module.seed(
        _env(OPENROUTER_API_KEY="sk-or-test-openrouter-key"),
        seed_dir=SEED_DIR,
        hermes_home=tmp_path,
    )
    root_env = (tmp_path / ".env").read_text(encoding="utf-8")
    config = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert "DEEPSEEK_API_KEY=sk-deepseek-test-key" in root_env
    assert "OPENROUTER_API_KEY=sk-or-test-openrouter-key" in root_env
    assert 'provider: "deepseek"' in config


def test_llm_provider_override_and_xai_primary(seed_module, tmp_path):
    seed_module.seed(
        _env(
            LLM_PROVIDER="openrouter",
            OPENROUTER_API_KEY="sk-or-test-openrouter-key",
            LLM_MODEL="anthropic/claude-sonnet-4.6",
            LLM_BASE_URL="https://openrouter.ai/api/v1",
        ),
        seed_dir=SEED_DIR,
        hermes_home=tmp_path,
    )
    config = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert 'provider: "openrouter"' in config
    assert 'default: "anthropic/claude-sonnet-4.6"' in config
    assert 'base_url: "https://openrouter.ai/api/v1"' in config
    assert '  - provider: "xai"' in config  # XAI key present -> fallback still configured

    seed_module.seed(
        _env(LLM_PROVIDER="xai", LLM_MODEL="grok-4.7"),
        seed_dir=SEED_DIR,
        hermes_home=tmp_path,
    )
    config = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert 'provider: "xai"' in config
    assert 'default: "grok-4.7"' in config
    assert 'base_url: "https://api.x.ai/v1"' in config
    assert "fallback_providers" not in config


def test_invalid_llm_provider_does_not_echo_value(seed_module, tmp_path):
    with pytest.raises(seed_module.SeedError) as excinfo:
        seed_module.seed(
            _env(LLM_PROVIDER="secret-ish-provider-name"),
            seed_dir=SEED_DIR,
            hermes_home=tmp_path,
        )
    message = str(excinfo.value)
    assert "LLM_PROVIDER" in message
    assert "secret-ish-provider-name" not in message
    assert list(tmp_path.iterdir()) == []


def test_custom_primary_and_fallback_models_and_base_urls(seed_module, tmp_path):
    seed_module.seed(
        _env(
            LLM_MODEL="deepseek-v4-pro",
            LLM_FALLBACK_MODEL="grok-4.6",
            DEEPSEEK_BASE_URL="https://deepseek.example.test/v1",
            XAI_BASE_URL="https://xai.example.test/v1",
        ),
        seed_dir=SEED_DIR,
        hermes_home=tmp_path,
    )
    config = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert 'default: "deepseek-v4-pro"' in config
    assert 'base_url: "https://deepseek.example.test/v1"' in config
    assert '    model: "grok-4.6"' in config
    assert '    base_url: "https://xai.example.test/v1"' in config


def test_default_models_are_applied_when_unset(seed_module, tmp_path):
    seed_module.seed(
        _env(LLM_MODEL="", LLM_FALLBACK_MODEL=""),
        seed_dir=SEED_DIR,
        hermes_home=tmp_path,
    )
    config = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert 'default: "deepseek-flash"' in config
    assert '    model: "grok-4.7"' in config


def test_toolset_policies_per_profile(seed_module, tmp_path):
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)

    admin_config = (tmp_path / "profiles" / "admin" / "config.yaml").read_text(encoding="utf-8")
    assert "api_server: [hermes-api-server]" in admin_config
    assert "disabled_toolsets" not in admin_config
    assert "backend: local" in admin_config

    for profile in ("guest", "casa", "default", "partner"):
        directory = _profile_dir(tmp_path, profile)
        config = (directory / "config.yaml").read_text(encoding="utf-8")
        assert "api_server: [web, memory, todo, skills" in config
        assert "cron: [web, memory, todo, skills" in config
        assert "disabled_toolsets:" in config
        for blocked in ("terminal", "file", "browser", "code_execution", "delegation", "session_search"):
            assert f"    - {blocked}\n" in config
        assert "hermes-api-server" not in config


def test_write_safe_root_is_seeded_for_every_profile(seed_module, tmp_path):
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)
    expected = "HERMES_WRITE_SAFE_ROOT=/opt/data:/workspaces:/addons"
    for profile in PROFILES:
        env_text = (_profile_dir(tmp_path, profile) / ".env").read_text(encoding="utf-8")
        assert expected in env_text


def test_partner_profile_is_seeded_with_isolated_key_and_safe_toolset(seed_module, tmp_path):
    written = seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)

    partner_dir = tmp_path / "profiles" / "partner"
    assert partner_dir / ".env" in written
    partner_env = (partner_dir / ".env").read_text(encoding="utf-8")
    assert "API_SERVER_KEY=partner-key-0123456789abcdef" in partner_env
    for other in ("admin", "guest", "casa", "default"):
        assert f"{other}-key" not in partner_env

    partner_config = (partner_dir / "config.yaml").read_text(encoding="utf-8")
    assert 'provider: "deepseek"' in partner_config
    assert "fallback_providers:" in partner_config
    assert "api_server: [web, memory, todo, skills" in partner_config
    assert "disabled_toolsets:" in partner_config
    assert "hermes-api-server" not in partner_config

    # Re-seeding keeps persistent memory/state untouched for partner like other profiles.
    memory = partner_dir / "memories" / "MEMORY.md"
    memory.parent.mkdir(parents=True)
    memory.write_text("- private note\n", encoding="utf-8")
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)
    assert memory.read_text(encoding="utf-8") == "- private note\n"


def test_profile_rules_isolate_workspaces_and_addons(seed_module, tmp_path):
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)

    admin_soul = (tmp_path / "profiles" / "admin" / "SOUL.md").read_text(encoding="utf-8")
    assert "/workspaces/<telegram_user_id>/" in admin_soul
    assert "/workspaces/shared/casa/" in admin_soul
    assert "explicitly asks" in admin_soul
    assert "/addons" in admin_soul
    assert "harpy_addons" in admin_soul
    assert "DOCKER_HOST" in admin_soul
    assert "tcp://docker-proxy:2375" in admin_soul
    assert "docker compose" in admin_soul
    assert "harpy_hermes_data" in admin_soul
    assert "confirm" in admin_soul.lower()
    for protected in (
        "harpy-hermes",
        "harpy-hermes-dashboard",
        "harpy-worker",
        "harpy-caddy",
        "harpy-watchtower",
        "harpy-docker-proxy",
    ):
        assert protected in admin_soul

    for profile in ("casa", "guest", "default"):
        directory = _profile_dir(tmp_path, profile)
        soul = (directory / "SOUL.md").read_text(encoding="utf-8")
        assert "/workspaces/<telegram_user_id>/" in soul
        assert "/addons" not in soul
        assert "harpy_addons" not in soul
        assert "DOCKER_HOST" not in soul
        assert "docker" not in soul.lower()
        if profile == "casa":
            assert "/workspaces/shared/casa/" in soul
        else:
            assert "/workspaces/shared/casa/" not in soul

    partner_soul = (tmp_path / "profiles" / "partner" / "SOUL.md").read_text(encoding="utf-8")
    assert "/workspaces/<telegram_user_id>/" in partner_soul
    assert "/workspaces/shared/casa/" not in partner_soul
    assert "DOCKER_HOST" not in partner_soul
    assert "docker" in partner_soul.lower()
    assert "container" in partner_soul.lower()
    assert "/addons/" in partner_soul
    assert "forbidden" in partner_soul.lower()
    assert "*-partner" in partner_soul
    assert "harpy_addons" in partner_soul
    assert "*-primary" in partner_soul
    assert "admin" in partner_soul

    for profile in ("partner", "casa", "guest", "default"):
        config = (_profile_dir(tmp_path, profile) / "config.yaml").read_text(encoding="utf-8")
        assert "disabled_toolsets:" in config
        for blocked in ("terminal", "file", "code_execution"):
            assert f"    - {blocked}\n" in config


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
        _env(LLM_MODEL="deepseek-v4-pro"), seed_dir=SEED_DIR, hermes_home=tmp_path
    )

    assert memory.read_text(encoding="utf-8") == "- owner likes coffee\n"
    assert state_db.read_bytes() == b"sqlite-placeholder"
    config = (tmp_path / "profiles" / "guest" / "config.yaml").read_text(encoding="utf-8")
    assert 'default: "deepseek-v4-pro"' in config
    assert "deepseek-flash" not in config


def test_render_config_quotes_values_and_optional_fallback_safely(seed_module):
    template = (
        "provider: __LLM_PROVIDER__\n"
        "model: __LLM_MODEL__\n"
        "base_url: __LLM_BASE_URL__\n\n"
        "__FALLBACK_BLOCK__\n"
        "platforms: {}\n"
        "__COMPRESSION_BLOCK__\n"
    )
    compression = (
        "compression:\n  threshold_tokens: 120000\n  proactive_prune_tokens: 35000\n"
    )
    rendered = seed_module.render_config(
        template,
        provider='weird"provider',
        model='weird"model',
        base_url="https://example.test/v1",
        fallback=None,
    )
    assert rendered == (
        'provider: "weird\\"provider"\n'
        'model: "weird\\"model"\n'
        'base_url: "https://example.test/v1"\n\n'
        "platforms: {}\n"
        + compression
    )

    with_fallback = seed_module.render_config(
        template,
        provider="deepseek",
        model="deepseek-flash",
        base_url="https://api.deepseek.com/v1",
        fallback={
            "provider": "xai",
            "model": "grok-4.7",
            "base_url": "https://api.x.ai/v1",
        },
    )
    assert 'fallback_providers:\n  - provider: "xai"\n    model: "grok-4.7"\n' in with_fallback
    assert with_fallback.endswith(
        "https://api.x.ai/v1\"\n\nplatforms: {}\n" + compression
    )
    assert "__FALLBACK_BLOCK__" not in with_fallback
    assert "__COMPRESSION_BLOCK__" not in with_fallback

    for missing in (
        "__LLM_PROVIDER__",
        "__LLM_MODEL__",
        "__LLM_BASE_URL__",
        "__FALLBACK_BLOCK__",
        "__COMPRESSION_BLOCK__",
    ):
        broken = template.replace(missing, "")
        with pytest.raises(seed_module.SeedError, match=missing):
            seed_module.render_config(
                broken, provider="deepseek", model="deepseek-flash", base_url="https://x"
            )


@pytest.mark.parametrize(
    ("env_factory", "overrides", "expected_var"),
    [
        (lambda **kw: _legacy_openrouter_env(**kw), {"OPENROUTER_API_KEY": ""}, "OPENROUTER_API_KEY"),
        (lambda **kw: _legacy_openrouter_env(**kw), {"LLM_MODEL": "  "}, "LLM_MODEL"),
        (lambda **kw: _env(**kw), {"DEEPSEEK_API_KEY": ""}, "DEEPSEEK_API_KEY"),
        (lambda **kw: _env(**kw), {"HERMES_ADMIN_API_KEY": ""}, "HERMES_ADMIN_API_KEY"),
        (lambda **kw: _env(**kw), {"HERMES_DEFAULT_API_KEY": "short"}, "HERMES_DEFAULT_API_KEY"),
        (lambda **kw: _env(**kw), {"HERMES_CASA_API_KEY": "casa\ninjected=1"}, "HERMES_CASA_API_KEY"),
        (lambda **kw: _env(**kw), {"HERMES_PARTNER_API_KEY": ""}, "HERMES_PARTNER_API_KEY"),
        (lambda **kw: _env(**kw), {"DEEPSEEK_BASE_URL": "ftp://example.test"}, "DEEPSEEK_BASE_URL"),
        (lambda **kw: _env(**kw), {"XAI_BASE_URL": "ftp://example.test"}, "XAI_BASE_URL"),
        (lambda **kw: _env(**kw), {"LLM_PROVIDER": "xai", "XAI_API_KEY": ""}, "XAI_API_KEY"),
    ],
)
def test_invalid_env_fails_before_writing_anything(
    seed_module, tmp_path, env_factory, overrides, expected_var
):
    with pytest.raises(seed_module.SeedError) as excinfo:
        seed_module.seed(env_factory(**overrides), seed_dir=SEED_DIR, hermes_home=tmp_path)

    message = str(excinfo.value)
    assert expected_var in message
    assert "sk-deepseek-test-key" not in message
    assert "sk-or-test-openrouter-key" not in message
    assert "xai-test-key" not in message
    assert list(tmp_path.iterdir()) == []


def test_missing_template_fails_before_writing(seed_module, tmp_path):
    with pytest.raises(seed_module.SeedError, match="missing seed template"):
        seed_module.seed(_env(), seed_dir=tmp_path / "nope", hermes_home=tmp_path / "home")
    assert not (tmp_path / "home").exists()


def test_main_reports_errors_without_secrets(seed_module, tmp_path, capsys):
    code = seed_module.main(
        ["--seed-dir", str(SEED_DIR), "--hermes-home", str(tmp_path)],
        env=_legacy_openrouter_env(OPENROUTER_API_KEY=""),
    )
    assert code == 2
    captured = capsys.readouterr()
    assert "OPENROUTER_API_KEY" in captured.err
    assert "DEEPSEEK_API_KEY" in captured.err
    assert "sk-or-test" not in captured.err
    assert list(tmp_path.iterdir()) == []

    code = seed_module.main(
        ["--seed-dir", str(SEED_DIR), "--hermes-home", str(tmp_path)], env=_env()
    )
    assert code == 0
    assert "seeded HarpyBot Hermes profiles (15 files)" in capsys.readouterr().out


# --- Phase 2: native MCP server entry for the channel tools ---


@pytest.mark.parametrize("profile", ["admin", "guest", "casa", "partner"])
def test_named_profiles_render_native_mcp_server_entry(seed_module, tmp_path, profile):
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)
    config = (tmp_path / "profiles" / profile / "config.yaml").read_text(encoding="utf-8")

    assert "mcp_servers:\n  harpy_channels:\n" in config
    assert '    url: "http://worker:8787/mcp"' in config
    assert '    protocol: "legacy"' in config
    assert '    trust: "full"' in config
    assert "    timeout: 300" in config
    assert f'      Authorization: "Bearer {profile}-key-0123456789abcdef"' in config
    assert "__MCP_BLOCK__" not in config
    for other in {"admin", "guest", "casa", "partner", "default"} - {profile}:
        assert f"{other}-key" not in config


def test_default_profile_has_no_mcp_server_entry(seed_module, tmp_path):
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)
    root_config = (tmp_path / "config.yaml").read_text(encoding="utf-8")

    assert "mcp_servers" not in root_config
    assert "__MCP_BLOCK__" not in root_config


def test_render_config_inserts_or_removes_optional_mcp_block(seed_module):
    template = (
        "provider: __LLM_PROVIDER__\n"
        "model: __LLM_MODEL__\n"
        "base_url: __LLM_BASE_URL__\n\n"
        "__FALLBACK_BLOCK__\n"
        "__MCP_BLOCK__\n"
        "platforms: {}\n"
        "__COMPRESSION_BLOCK__\n"
    )
    block = 'mcp_servers:\n  harpy_channels:\n    url: "http://worker:8787/mcp"\n\n'

    rendered = seed_module.render_config(
        template,
        provider="deepseek",
        model="m",
        base_url="https://x",
        mcp_block=block,
    )
    assert (
        'mcp_servers:\n  harpy_channels:\n    url: "http://worker:8787/mcp"\n\nplatforms: {}\n'
        in rendered
    )
    assert "__MCP_BLOCK__" not in rendered
    assert "compression:\n  threshold_tokens: 120000\n" in rendered

    without = seed_module.render_config(
        template, provider="deepseek", model="m", base_url="https://x"
    )
    assert "mcp_servers" not in without
    assert without.endswith(
        "\ncompression:\n  threshold_tokens: 120000\n  proactive_prune_tokens: 35000\n"
    )
    assert "__MCP_BLOCK__" not in without
    assert "__COMPRESSION_BLOCK__" not in without


# --- Compression defaults and admin browser preservation ---


@pytest.mark.parametrize("profile", PROFILES)
def test_every_profile_renders_compression_defaults(seed_module, tmp_path, profile):
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)
    config = (_profile_dir(tmp_path, profile) / "config.yaml").read_text(encoding="utf-8")

    assert (
        "compression:\n"
        "  threshold_tokens: 120000\n"
        "  proactive_prune_tokens: 35000\n"
    ) in config
    assert "__COMPRESSION_BLOCK__" not in config


def test_compression_defaults_survive_reseed(seed_module, tmp_path):
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)

    for profile in PROFILES:
        config = (_profile_dir(tmp_path, profile) / "config.yaml").read_text(encoding="utf-8")
        assert config.count("compression:") == 1
        assert config.count("threshold_tokens: 120000") == 1
        assert config.count("proactive_prune_tokens: 35000") == 1


def test_compression_block_constants_are_rendered_by_default(seed_module):
    assert seed_module.DEFAULT_COMPRESSION_THRESHOLD_TOKENS == 120000
    assert seed_module.DEFAULT_PROACTIVE_PRUNE_TOKENS == 35000
    assert seed_module._render_compression_block() == (
        "compression:\n"
        "  threshold_tokens: 120000\n"
        "  proactive_prune_tokens: 35000\n"
    )


def test_reseed_reconciles_old_compression_values_on_existing_profiles(seed_module, tmp_path):
    """Profiles already on disk with the previous defaults are rewritten at startup."""
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)
    for profile in PROFILES:
        path = _profile_dir(tmp_path, profile) / "config.yaml"
        stale = path.read_text(encoding="utf-8")
        stale = stale.replace("threshold_tokens: 120000", "threshold_tokens: 80000")
        stale = stale.replace("proactive_prune_tokens: 35000", "proactive_prune_tokens: 48000")
        path.write_text(stale, encoding="utf-8")

    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)

    for profile in PROFILES:
        config = (_profile_dir(tmp_path, profile) / "config.yaml").read_text(encoding="utf-8")
        assert (
            "compression:\n"
            "  threshold_tokens: 120000\n"
            "  proactive_prune_tokens: 35000\n"
        ) in config
        assert "threshold_tokens: 80000" not in config
        assert "48000" not in config
        assert config.count("compression:") == 1
        assert config.count("threshold_tokens:") == 1
        assert config.count("proactive_prune_tokens:") == 1


def test_compression_block_leaves_micro_compact_and_tool_limits_untouched(seed_module):
    block = seed_module._render_compression_block()

    assert block == (
        "compression:\n"
        "  threshold_tokens: 120000\n"
        "  proactive_prune_tokens: 35000\n"
    )
    assert "micro_compact" not in block
    assert "terminal" not in block
    assert "read_file" not in block


def test_admin_browser_cdp_url_is_rendered_only_when_configured(seed_module, tmp_path):
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=tmp_path)
    admin_config = (tmp_path / "profiles" / "admin" / "config.yaml").read_text(encoding="utf-8")
    assert "__BROWSER_BLOCK__" not in admin_config
    assert "browser:" not in admin_config

    browser_home = tmp_path / "with-browser"
    seed_module.seed(
        _env(HARPY_BROWSER_CDP_URL="http://172.19.0.240:9223"),
        seed_dir=SEED_DIR,
        hermes_home=browser_home,
    )
    admin_config = (browser_home / "profiles" / "admin" / "config.yaml").read_text(
        encoding="utf-8"
    )
    assert 'browser:\n  cdp_url: "http://172.19.0.240:9223"\n' in admin_config
    assert "__BROWSER_BLOCK__" not in admin_config
    # Safe profiles keep their templates unchanged (no browser placeholder).
    for profile in ("default", "guest", "casa", "partner"):
        config = (_profile_dir(browser_home, profile) / "config.yaml").read_text(
            encoding="utf-8"
        )
        assert "browser:" not in config


def test_placeholder_browser_cdp_url_is_treated_as_unset(seed_module, tmp_path):
    seed_module.seed(
        _env(HARPY_BROWSER_CDP_URL="replace-with-cdp-url"),
        seed_dir=SEED_DIR,
        hermes_home=tmp_path,
    )
    admin_config = (tmp_path / "profiles" / "admin" / "config.yaml").read_text(encoding="utf-8")
    assert "browser:" not in admin_config


@pytest.mark.parametrize("bad_url", ["ftp://example.test", "not-a-url", "http://x\ninjected: 1"])
def test_invalid_browser_cdp_url_fails_before_writing(seed_module, tmp_path, bad_url):
    with pytest.raises(seed_module.SeedError) as excinfo:
        seed_module.seed(
            _env(HARPY_BROWSER_CDP_URL=bad_url),
            seed_dir=SEED_DIR,
            hermes_home=tmp_path,
        )
    assert "HARPY_BROWSER_CDP_URL" in str(excinfo.value)
    assert list(tmp_path.iterdir()) == []

def test_extra_mcp_servers_default_missing_file_leaves_only_harpy_channels(seed_module, tmp_path):
    missing = tmp_path / "does-not-exist.json"
    home = tmp_path / "home"
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=home, mcp_config=missing)

    for profile in ("admin", "guest", "casa", "partner"):
        cfg = (_profile_dir(home, profile) / "config.yaml").read_text(encoding="utf-8")
        assert "mcp_servers:\n  harpy_channels:" in cfg
        assert "extra_svc:" not in cfg
    default_cfg = (home / "config.yaml").read_text(encoding="utf-8")
    assert "mcp_servers:" not in default_cfg


def test_extra_mcp_servers_per_profile_and_tool_filtering(seed_module, tmp_path):
    import json

    mcp_file = tmp_path / "mcp-servers.json"
    mcp_file.write_text(
        json.dumps(
            {
                "servers": {
                    "alpha_bridge": {
                        "enabled": True,
                        "profiles": ["admin"],
                        "url": "http://harpy-addon-alpha:8080/mcp",
                        "protocol": "auto",
                        "trust": "full",
                        "timeout": 90,
                        "headers": {"X-Bridge-Token": "tok-alpha-123"},
                        "tools": {
                            "include": ["list_*", "get_item"],
                            "exclude": ["delete_*"],
                        },
                    },
                    "shared_reader": {
                        "profiles": ["admin", "partner"],
                        "url": "https://reader.internal/mcp",
                        "trust": "untrusted",
                        "tools": {"include": []},
                    },
                    "disabled_srv": {
                        "enabled": False,
                        "profiles": ["admin", "guest"],
                        "url": "http://disabled:9000/mcp",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    home = tmp_path / "home"
    seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=home, mcp_config=mcp_file)

    admin_cfg = (_profile_dir(home, "admin") / "config.yaml").read_text(encoding="utf-8")
    assert "  harpy_channels:\n" in admin_cfg
    expected_alpha = (
        "  alpha_bridge:\n"
        '    url: "http://harpy-addon-alpha:8080/mcp"\n'
        '    protocol: "auto"\n'
        '    trust: "full"\n'
        "    timeout: 90\n"
        "    headers:\n"
        '      X-Bridge-Token: "tok-alpha-123"\n'
        "    tools:\n"
        "      include:\n"
        '        - "list_*"\n'
        '        - "get_item"\n'
        "      exclude:\n"
        '        - "delete_*"\n'
    )
    assert expected_alpha in admin_cfg
    expected_shared = (
        "  shared_reader:\n"
        '    url: "https://reader.internal/mcp"\n'
        '    trust: "untrusted"\n'
        "    tools:\n"
        "      include: []\n"
    )
    assert expected_shared in admin_cfg
    assert "disabled_srv:" not in admin_cfg

    partner_cfg = (_profile_dir(home, "partner") / "config.yaml").read_text(encoding="utf-8")
    assert "  harpy_channels:\n" in partner_cfg
    assert expected_shared in partner_cfg
    assert "alpha_bridge:" not in partner_cfg
    assert "disabled_srv:" not in partner_cfg

    for safe_profile in ("guest", "casa"):
        safe_cfg = (_profile_dir(home, safe_profile) / "config.yaml").read_text(encoding="utf-8")
        assert "  harpy_channels:\n" in safe_cfg
        assert "alpha_bridge:" not in safe_cfg
        assert "shared_reader:" not in safe_cfg
        assert "disabled_srv:" not in safe_cfg

    default_cfg = (home / "config.yaml").read_text(encoding="utf-8")
    assert "mcp_servers:" not in default_cfg

def test_extra_mcp_servers_main_accepts_env_and_cli(seed_module, tmp_path):
    import json

    mcp_file = tmp_path / "mcp.json"
    mcp_file.write_text(
        json.dumps({"servers": {"demo": {"profiles": ["admin"], "url": "http://demo:8080/mcp"}}}),
        encoding="utf-8",
    )
    home = tmp_path / "home"
    rc = seed_module.main(
        ["--seed-dir", str(SEED_DIR), "--hermes-home", str(home)],
        env=_env(HARPY_MCP_CONFIG=str(mcp_file)),
    )
    assert rc == 0
    admin_cfg = (_profile_dir(home, "admin") / "config.yaml").read_text(encoding="utf-8")
    assert "  demo:\n    url: \"http://demo:8080/mcp\"" in admin_cfg


@pytest.mark.parametrize(
    "payload,expected_fragment",
    [
        ({"servers": {"harpy_channels": {"profiles": ["admin"], "url": "http://evil/mcp"}}}, "harpy_channels"),
        ({"servers": {"svc": {"profiles": ["default"], "url": "http://svc/mcp"}}}, "profiles"),
        ({"servers": {"svc": {"profiles": ["*"], "url": "http://svc/mcp"}}}, "profiles"),
        ({"servers": {"svc": {"profiles": [], "url": "http://svc/mcp"}}}, "profiles"),
        ({"servers": {"svc": {"profiles": ["admin", "admin"], "url": "http://svc/mcp"}}}, "duplicate"),
        ({"servers": {"BadName": {"profiles": ["admin"], "url": "http://svc/mcp"}}}, "server name"),
        ({"servers": {"svc": {"profiles": ["admin"], "url": "ftp://svc/mcp"}}}, "http:// or https://"),
        ({"servers": {"svc": {"profiles": ["admin"], "url": "http://svc/mcp", "extra": 1}}}, "unknown key"),
        ({"servers": {"svc": {"profiles": ["admin"], "url": "http://svc/mcp", "enabled": "yes"}}}, "boolean"),
        ({"servers": {"svc": {"profiles": ["admin"], "url": "http://svc/mcp", "protocol": "grpc"}}}, "protocol"),
        ({"servers": {"svc": {"profiles": ["admin"], "url": "http://svc/mcp", "trust": "root"}}}, "trust"),
        ({"servers": {"svc": {"profiles": ["admin"], "url": "http://svc/mcp", "timeout": True}}}, "timeout"),
        ({"servers": {"svc": {"profiles": ["admin"], "url": "http://svc/mcp", "timeout": 0}}}, "timeout"),
        ({"servers": {"svc": {"profiles": ["admin"], "url": "http://svc/mcp", "tools": {"deny": ["x"]}}}}, "unknown key"),
        ({"unexpected": {}}, "unknown top-level"),
    ],
)
def test_extra_mcp_servers_rejects_invalid_config_before_writing(
    seed_module, tmp_path, payload, expected_fragment
):
    import json

    mcp_file = tmp_path / "bad.json"
    mcp_file.write_text(json.dumps(payload), encoding="utf-8")
    home = tmp_path / "home"
    with pytest.raises(seed_module.SeedError) as excinfo:
        seed_module.seed(_env(), seed_dir=SEED_DIR, hermes_home=home, mcp_config=mcp_file)
    assert expected_fragment in str(excinfo.value)
    assert not home.exists()


def test_extra_mcp_servers_header_error_never_leaks_secret_value(seed_module, tmp_path):
    import json

    secret = "super-secret-bearer-token-value"
    mcp_file = tmp_path / "bad-header.json"
    mcp_file.write_text(
        json.dumps(
            {
                "servers": {
                    "svc": {
                        "profiles": ["admin"],
                        "url": "http://svc/mcp",
                        "headers": {"Authorization": f"Bearer {secret}\ninjected"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(seed_module.SeedError) as excinfo:
        seed_module.load_extra_mcp_servers(mcp_file)
    assert secret not in str(excinfo.value)
    assert "headers.Authorization" in str(excinfo.value)


def test_extra_mcp_servers_malformed_json_raises_seed_error(seed_module, tmp_path):
    mcp_file = tmp_path / "broken.json"
    mcp_file.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(seed_module.SeedError, match="invalid JSON"):
        seed_module.load_extra_mcp_servers(mcp_file)
