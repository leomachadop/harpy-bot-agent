from __future__ import annotations

import pytest

from worker.config import ConfigError, Settings
from worker.tests.conftest import BASE_ENV


def test_from_env_applies_defaults():
    settings = Settings.from_env(dict(BASE_ENV))

    assert settings.aws_region == "sa-east-1"
    assert settings.hermes_base_url == "http://hermes:8642"
    assert settings.hermes_model_alias == "hermes-agent"
    assert settings.sqs_wait_time_seconds == 20
    assert settings.sqs_max_messages == 1
    assert settings.max_message_attempts == 3
    assert settings.sqs_retry_delay_seconds == 15
    assert settings.sqs_visibility_heartbeat_seconds == 20.0
    assert settings.sqs_processing_visibility_seconds == 360
    assert settings.hermes_timeout_seconds == 300.0
    assert settings.hermes_run_poll_interval_seconds == 0.25
    assert settings.sqs_control_queue_url == ""
    assert settings.control_wait_time_seconds == 20
    assert settings.control_max_messages == 10
    assert settings.control_poll_error_backoff_seconds == 5.0
    assert settings.control_stop_max_age_seconds == 60.0
    assert settings.telegram_send_interval_seconds == 1.0
    assert settings.telegram_long_reply_threshold_chars == 3800
    assert settings.typing_interval_seconds == 4.0
    assert settings.heartbeat_path == "/tmp/worker-heartbeat"
    assert settings.workspaces_root == "/workspaces"
    assert settings.session_state_path == "/state/hermes-sessions.json"
    assert settings.tools_server_host == "0.0.0.0"
    assert settings.tools_server_port == 8787
    assert settings.tool_context_ttl_seconds == 900.0
    assert settings.harpy_power_dir == "/run/harpy-power"
    assert settings.hermes_api_keys == {
        "admin": BASE_ENV["HERMES_ADMIN_API_KEY"],
        "guest": BASE_ENV["HERMES_GUEST_API_KEY"],
        "casa": BASE_ENV["HERMES_CASA_API_KEY"],
        "partner": BASE_ENV["HERMES_PARTNER_API_KEY"],
    }


def test_from_env_parses_tools_server_overrides():
    env = dict(BASE_ENV)
    env.update(
        {
            "TOOLS_SERVER_HOST": "127.0.0.1",
            "TOOLS_SERVER_PORT": "0",
            "TOOL_CONTEXT_TTL_SECONDS": "60",
        }
    )
    settings = Settings.from_env(env)

    assert settings.tools_server_host == "127.0.0.1"
    assert settings.tools_server_port == 0
    assert settings.tool_context_ttl_seconds == 60.0


def test_from_env_parses_overrides():
    env = dict(BASE_ENV)
    env.update(
        {
            "AWS_REGION": "us-east-1",
            "HERMES_BASE_URL": "http://localhost:9999/",
            "SQS_WAIT_TIME_SECONDS": "10",
            "MAX_MESSAGE_ATTEMPTS": "5",
            "HERMES_TIMEOUT_SECONDS": "120.5",
            "HERMES_RUN_POLL_INTERVAL_SECONDS": "0.5",
            "SQS_CONTROL_QUEUE_URL": "https://sqs.sa-east-1.amazonaws.com/1/control",
            "CONTROL_WAIT_TIME_SECONDS": "5",
            "CONTROL_MAX_MESSAGES": "4",
            "CONTROL_POLL_ERROR_BACKOFF_SECONDS": "1.5",
            "CONTROL_STOP_MAX_AGE_SECONDS": "30",
            "ACTIVITY_FILE_PATH": "/state/activity.heartbeat",
            "WORKSPACES_ROOT": "/custom/workspaces",
            "HERMES_SESSION_STATE_PATH": "/state/sessions.json",
            "TELEGRAM_LONG_REPLY_THRESHOLD_CHARS": "2500",
            "HARPY_POWER_DIR": "/custom/power",
            "LOG_LEVEL": "debug",
        }
    )
    settings = Settings.from_env(env)

    assert settings.aws_region == "us-east-1"
    assert settings.hermes_base_url == "http://localhost:9999/"
    assert settings.sqs_wait_time_seconds == 10
    assert settings.max_message_attempts == 5
    assert settings.hermes_timeout_seconds == 120.5
    assert settings.hermes_run_poll_interval_seconds == 0.5
    assert settings.sqs_control_queue_url == "https://sqs.sa-east-1.amazonaws.com/1/control"
    assert settings.control_wait_time_seconds == 5
    assert settings.control_max_messages == 4
    assert settings.control_poll_error_backoff_seconds == 1.5
    assert settings.control_stop_max_age_seconds == 30.0
    assert settings.activity_file_path == "/state/activity.heartbeat"
    assert settings.workspaces_root == "/custom/workspaces"
    assert settings.session_state_path == "/state/sessions.json"
    assert settings.telegram_long_reply_threshold_chars == 2500
    assert settings.harpy_power_dir == "/custom/power"
    assert settings.log_level == "DEBUG"


@pytest.mark.parametrize(
    "missing",
    [
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "SQS_QUEUE_URL",
        "TELEGRAM_BOT_TOKEN",
        "HERMES_ADMIN_API_KEY",
        "HERMES_GUEST_API_KEY",
        "HERMES_CASA_API_KEY",
        "HERMES_PARTNER_API_KEY",
    ],
)
def test_missing_required_variable_names_only_the_variable(missing):
    env = dict(BASE_ENV)
    env.pop(missing)

    with pytest.raises(ConfigError) as excinfo:
        Settings.from_env(env)

    message = str(excinfo.value)
    assert missing in message
    for value in BASE_ENV.values():
        if value != env.get(missing):
            assert value not in message


def test_short_hermes_key_is_rejected_without_leaking_value():
    env = dict(BASE_ENV)
    env["HERMES_GUEST_API_KEY"] = "short-secret"

    with pytest.raises(ConfigError) as excinfo:
        Settings.from_env(env)

    message = str(excinfo.value)
    assert "HERMES_GUEST_API_KEY" in message
    assert "short-secret" not in message


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SQS_WAIT_TIME_SECONDS", "21"),
        ("SQS_WAIT_TIME_SECONDS", "-1"),
        ("SQS_MAX_MESSAGES", "0"),
        ("SQS_MAX_MESSAGES", "11"),
        ("MAX_MESSAGE_ATTEMPTS", "0"),
        ("SQS_RETRY_DELAY_SECONDS", "99999"),
        ("TELEGRAM_TIMEOUT_SECONDS", "0"),
        ("TELEGRAM_TIMEOUT_SECONDS", "not-a-number-secret"),
        ("SQS_VISIBILITY_HEARTBEAT_SECONDS", "-5"),
        ("SQS_PROCESSING_VISIBILITY_SECONDS", "5"),
        ("MAX_MESSAGE_ATTEMPTS", "3.5"),
        ("TOOLS_SERVER_PORT", "-1"),
        ("TOOLS_SERVER_PORT", "70000"),
        ("TOOLS_SERVER_PORT", "not-a-number-secret"),
        ("TOOL_CONTEXT_TTL_SECONDS", "0"),
        ("HERMES_RUN_POLL_INTERVAL_SECONDS", "-0.1"),
        ("CONTROL_WAIT_TIME_SECONDS", "21"),
        ("CONTROL_WAIT_TIME_SECONDS", "-1"),
        ("CONTROL_MAX_MESSAGES", "0"),
        ("CONTROL_MAX_MESSAGES", "11"),
        ("CONTROL_POLL_ERROR_BACKOFF_SECONDS", "-1"),
        ("CONTROL_STOP_MAX_AGE_SECONDS", "-1"),
        ("TELEGRAM_LONG_REPLY_THRESHOLD_CHARS", "0"),
        ("TELEGRAM_LONG_REPLY_THRESHOLD_CHARS", "4097"),
        ("TELEGRAM_LONG_REPLY_THRESHOLD_CHARS", "not-a-number-secret"),
    ],
)
def test_invalid_numeric_values_are_rejected_safely(name, value):
    env = dict(BASE_ENV)
    env[name] = value

    with pytest.raises(ConfigError) as excinfo:
        Settings.from_env(env)

    message = str(excinfo.value)
    assert name in message
    if "secret" in value:
        assert value not in message


def test_document_convert_timeout_default_and_override():
    default_settings = Settings.from_env(dict(BASE_ENV))
    assert default_settings.document_convert_timeout_seconds == 60.0

    env = dict(BASE_ENV)
    env["DOCUMENT_CONVERT_TIMEOUT_SECONDS"] = "90.5"
    override = Settings.from_env(env)
    assert override.document_convert_timeout_seconds == 90.5

    bad = dict(BASE_ENV)
    bad["DOCUMENT_CONVERT_TIMEOUT_SECONDS"] = "0.5"
    with pytest.raises(ConfigError) as excinfo:
        Settings.from_env(bad)
    assert "DOCUMENT_CONVERT_TIMEOUT_SECONDS" in str(excinfo.value)
