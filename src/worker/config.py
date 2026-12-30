"""Worker configuration loaded from environment variables.

Error messages only ever name the offending variable, never its value, so
secrets cannot leak through configuration errors.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Mapping

PROFILE_NAMES: tuple[str, ...] = ("admin", "guest", "casa", "partner")
MIN_HERMES_API_KEY_LENGTH = 16

DEFAULT_AWS_REGION = "sa-east-1"
DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"
DEFAULT_HERMES_BASE_URL = "http://hermes:8642"
DEFAULT_HERMES_MODEL_ALIAS = "hermes-agent"
DEFAULT_HEARTBEAT_PATH = "/tmp/worker-heartbeat"
DEFAULT_WORKSPACES_ROOT = "/workspaces"
DEFAULT_SESSION_STATE_PATH = "/state/hermes-sessions.json"
DEFAULT_TOOLS_SERVER_HOST = "0.0.0.0"
DEFAULT_TOOLS_SERVER_PORT = 8787
DEFAULT_HARPY_POWER_DIR = "/run/harpy-power"
DEFAULT_TOOL_CONTEXT_TTL_SECONDS = 900.0
DEFAULT_HERMES_RUN_POLL_INTERVAL_SECONDS = 0.25
DEFAULT_CONTROL_WAIT_TIME_SECONDS = 20
DEFAULT_CONTROL_MAX_MESSAGES = 10
DEFAULT_CONTROL_POLL_ERROR_BACKOFF_SECONDS = 5.0
DEFAULT_CONTROL_STOP_MAX_AGE_SECONDS = 60.0
DEFAULT_ERROR_REPLY_TEXT = (
    "Sorry, I could not process your message right now. "
    "Please try again in a few minutes."
)
DEFAULT_TELEGRAM_LONG_REPLY_THRESHOLD_CHARS = 3800
MAX_TELEGRAM_LONG_REPLY_THRESHOLD_CHARS = 4096
DEFAULT_DOCUMENT_CONVERT_TIMEOUT_SECONDS = 60.0
DEFAULT_MISSIONS_DEBOUNCE_SECONDS = 12.0
DEFAULT_MISSIONS_OUTBOUND_TIMEOUT_SECONDS = 15.0
DEFAULT_MISSIONS_DEFAULT_PROFILE = "admin"
DEFAULT_MISSIONS_SCHEDULER_INTERVAL_SECONDS = 60.0
DEFAULT_MISSIONS_NOTIFICATION_LANGUAGE = "pt-BR"
DEFAULT_MISSIONS_DISPLAY_TIMEZONE = "America/Sao_Paulo"
DEFAULT_MISSIONS_FOLLOWUP_AFTER_HOURS = 24.0
DEFAULT_MISSIONS_MAX_FOLLOWUPS = 1
DEFAULT_MISSIONS_DEFAULT_FOLLOWUP_TEMPLATE = ""
DEFAULT_MISSIONS_DEFAULT_QUIET_HOURS = ""
DEFAULT_REPLY_DRAFTS_TTL_SECONDS = 86400.0
DEFAULT_MASCOT_STICKER_SET = ""
DEFAULT_MASCOT_THINK_DELAY_SECONDS = 8.0
DEFAULT_MASCOT_COOLDOWN_SECONDS = 30.0


class ConfigError(Exception):
    """Missing or invalid environment variable (message names the variable only)."""


@dataclass(frozen=True)
class Settings:
    """Validated worker settings."""

    aws_region: str
    aws_access_key_id: str
    aws_secret_access_key: str
    sqs_queue_url: str
    telegram_bot_token: str
    hermes_api_keys: dict[str, str] = field(default_factory=dict)

    telegram_api_base: str = DEFAULT_TELEGRAM_API_BASE
    telegram_timeout_seconds: float = 15.0
    telegram_send_interval_seconds: float = 1.0
    telegram_max_retries: int = 3
    telegram_long_reply_threshold_chars: int = DEFAULT_TELEGRAM_LONG_REPLY_THRESHOLD_CHARS
    typing_interval_seconds: float = 4.0

    hermes_base_url: str = DEFAULT_HERMES_BASE_URL
    hermes_model_alias: str = DEFAULT_HERMES_MODEL_ALIAS
    hermes_timeout_seconds: float = 300.0
    hermes_connect_timeout_seconds: float = 10.0
    hermes_run_poll_interval_seconds: float = DEFAULT_HERMES_RUN_POLL_INTERVAL_SECONDS

    sqs_wait_time_seconds: int = 20
    sqs_max_messages: int = 1
    sqs_visibility_heartbeat_seconds: float = 20.0
    sqs_processing_visibility_seconds: int = 360
    sqs_retry_delay_seconds: int = 15
    max_message_attempts: int = 3
    poll_error_backoff_seconds: float = 5.0

    sqs_control_queue_url: str = ""
    control_wait_time_seconds: int = DEFAULT_CONTROL_WAIT_TIME_SECONDS
    control_max_messages: int = DEFAULT_CONTROL_MAX_MESSAGES
    control_poll_error_backoff_seconds: float = DEFAULT_CONTROL_POLL_ERROR_BACKOFF_SECONDS
    control_stop_max_age_seconds: float = DEFAULT_CONTROL_STOP_MAX_AGE_SECONDS

    error_reply_text: str = DEFAULT_ERROR_REPLY_TEXT
    heartbeat_path: str = DEFAULT_HEARTBEAT_PATH
    heartbeat_max_age_seconds: float = 90.0
    activity_file_path: str = ""
    workspaces_root: str = DEFAULT_WORKSPACES_ROOT
    session_state_path: str = DEFAULT_SESSION_STATE_PATH
    tools_server_host: str = DEFAULT_TOOLS_SERVER_HOST
    tools_server_port: int = DEFAULT_TOOLS_SERVER_PORT
    tool_context_ttl_seconds: float = DEFAULT_TOOL_CONTEXT_TTL_SECONDS
    harpy_power_dir: str = DEFAULT_HARPY_POWER_DIR
    document_convert_timeout_seconds: float = DEFAULT_DOCUMENT_CONVERT_TIMEOUT_SECONDS
    missions_webhook_secret: str = ""
    missions_outbound_url: str = ""
    missions_outbound_auth_header: str = ""
    missions_outbound_auth_value: str = ""
    missions_outbound_timeout_seconds: float = DEFAULT_MISSIONS_OUTBOUND_TIMEOUT_SECONDS
    missions_debounce_seconds: float = DEFAULT_MISSIONS_DEBOUNCE_SECONDS
    missions_default_profile: str = DEFAULT_MISSIONS_DEFAULT_PROFILE
    missions_scheduler_interval_seconds: float = DEFAULT_MISSIONS_SCHEDULER_INTERVAL_SECONDS
    missions_notification_language: str = DEFAULT_MISSIONS_NOTIFICATION_LANGUAGE
    missions_display_timezone: str = DEFAULT_MISSIONS_DISPLAY_TIMEZONE
    missions_owner_takeover_on_from_me: bool = False
    missions_followup_after_hours: float = DEFAULT_MISSIONS_FOLLOWUP_AFTER_HOURS
    missions_max_followups: int = DEFAULT_MISSIONS_MAX_FOLLOWUPS
    missions_default_followup_template: str = DEFAULT_MISSIONS_DEFAULT_FOLLOWUP_TEMPLATE
    missions_default_quiet_hours: str = DEFAULT_MISSIONS_DEFAULT_QUIET_HOURS
    contact_notices_webhook_secret: str = ""
    reply_drafts_ttl_seconds: float = DEFAULT_REPLY_DRAFTS_TTL_SECONDS
    mascot_sticker_set: str = DEFAULT_MASCOT_STICKER_SET
    mascot_think_delay_seconds: float = DEFAULT_MASCOT_THINK_DELAY_SECONDS
    mascot_cooldown_seconds: float = DEFAULT_MASCOT_COOLDOWN_SECONDS
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        source = os.environ if env is None else env

        api_keys: dict[str, str] = {}
        for profile in PROFILE_NAMES:
            name = f"HERMES_{profile.upper()}_API_KEY"
            value = _required(source, name)
            if len(value) < MIN_HERMES_API_KEY_LENGTH:
                raise ConfigError(
                    f"{name} must be at least {MIN_HERMES_API_KEY_LENGTH} characters "
                    "(Hermes API_SERVER_KEY minimum)"
                )
            api_keys[profile] = value

        return cls(
            aws_region=_optional(source, "AWS_REGION", DEFAULT_AWS_REGION),
            aws_access_key_id=_required(source, "AWS_ACCESS_KEY_ID"),
            aws_secret_access_key=_required(source, "AWS_SECRET_ACCESS_KEY"),
            sqs_queue_url=_required(source, "SQS_QUEUE_URL"),
            telegram_bot_token=_required(source, "TELEGRAM_BOT_TOKEN"),
            hermes_api_keys=api_keys,
            telegram_api_base=_optional(source, "TELEGRAM_API_BASE", DEFAULT_TELEGRAM_API_BASE),
            telegram_timeout_seconds=_number(source, "TELEGRAM_TIMEOUT_SECONDS", 15.0, minimum=1.0),
            telegram_send_interval_seconds=_number(
                source, "TELEGRAM_SEND_INTERVAL_SECONDS", 1.0, minimum=0.0
            ),
            telegram_max_retries=_integer(source, "TELEGRAM_MAX_RETRIES", 3, minimum=0),
            telegram_long_reply_threshold_chars=_integer(
                source,
                "TELEGRAM_LONG_REPLY_THRESHOLD_CHARS",
                DEFAULT_TELEGRAM_LONG_REPLY_THRESHOLD_CHARS,
                minimum=1,
                maximum=MAX_TELEGRAM_LONG_REPLY_THRESHOLD_CHARS,
            ),
            typing_interval_seconds=_number(source, "TYPING_INTERVAL_SECONDS", 4.0, minimum=0.0),
            hermes_base_url=_optional(source, "HERMES_BASE_URL", DEFAULT_HERMES_BASE_URL),
            hermes_model_alias=_optional(source, "HERMES_MODEL_ALIAS", DEFAULT_HERMES_MODEL_ALIAS),
            hermes_timeout_seconds=_number(source, "HERMES_TIMEOUT_SECONDS", 300.0, minimum=1.0),
            hermes_connect_timeout_seconds=_number(
                source, "HERMES_CONNECT_TIMEOUT_SECONDS", 10.0, minimum=1.0
            ),
            hermes_run_poll_interval_seconds=_number(
                source,
                "HERMES_RUN_POLL_INTERVAL_SECONDS",
                DEFAULT_HERMES_RUN_POLL_INTERVAL_SECONDS,
                minimum=0.0,
            ),
            sqs_wait_time_seconds=_integer(
                source, "SQS_WAIT_TIME_SECONDS", 20, minimum=0, maximum=20
            ),
            sqs_max_messages=_integer(source, "SQS_MAX_MESSAGES", 1, minimum=1, maximum=10),
            sqs_visibility_heartbeat_seconds=_number(
                source, "SQS_VISIBILITY_HEARTBEAT_SECONDS", 20.0, minimum=0.0
            ),
            sqs_processing_visibility_seconds=_integer(
                source, "SQS_PROCESSING_VISIBILITY_SECONDS", 360, minimum=10
            ),
            sqs_retry_delay_seconds=_integer(
                source, "SQS_RETRY_DELAY_SECONDS", 15, minimum=0, maximum=43200
            ),
            max_message_attempts=_integer(source, "MAX_MESSAGE_ATTEMPTS", 3, minimum=1),
            poll_error_backoff_seconds=_number(
                source, "POLL_ERROR_BACKOFF_SECONDS", 5.0, minimum=0.0
            ),
            sqs_control_queue_url=_optional(source, "SQS_CONTROL_QUEUE_URL", ""),
            control_wait_time_seconds=_integer(
                source,
                "CONTROL_WAIT_TIME_SECONDS",
                DEFAULT_CONTROL_WAIT_TIME_SECONDS,
                minimum=0,
                maximum=20,
            ),
            control_max_messages=_integer(
                source,
                "CONTROL_MAX_MESSAGES",
                DEFAULT_CONTROL_MAX_MESSAGES,
                minimum=1,
                maximum=10,
            ),
            control_poll_error_backoff_seconds=_number(
                source,
                "CONTROL_POLL_ERROR_BACKOFF_SECONDS",
                DEFAULT_CONTROL_POLL_ERROR_BACKOFF_SECONDS,
                minimum=0.0,
            ),
            control_stop_max_age_seconds=_number(
                source,
                "CONTROL_STOP_MAX_AGE_SECONDS",
                DEFAULT_CONTROL_STOP_MAX_AGE_SECONDS,
                minimum=0.0,
            ),
            error_reply_text=_optional(source, "ERROR_REPLY_TEXT", DEFAULT_ERROR_REPLY_TEXT),
            heartbeat_path=_optional(source, "WORKER_HEARTBEAT_PATH", DEFAULT_HEARTBEAT_PATH),
            heartbeat_max_age_seconds=_number(
                source, "WORKER_HEARTBEAT_MAX_AGE_SECONDS", 90.0, minimum=1.0
            ),
            activity_file_path=_optional(source, "ACTIVITY_FILE_PATH", ""),
            workspaces_root=_optional(
                source, "WORKSPACES_ROOT", DEFAULT_WORKSPACES_ROOT
            ),
            session_state_path=_optional(
                source, "HERMES_SESSION_STATE_PATH", DEFAULT_SESSION_STATE_PATH
            ),
            tools_server_host=_optional(
                source, "TOOLS_SERVER_HOST", DEFAULT_TOOLS_SERVER_HOST
            ),
            tools_server_port=_integer(
                source, "TOOLS_SERVER_PORT", DEFAULT_TOOLS_SERVER_PORT, minimum=0, maximum=65535
            ),
            tool_context_ttl_seconds=_number(
                source, "TOOL_CONTEXT_TTL_SECONDS", DEFAULT_TOOL_CONTEXT_TTL_SECONDS, minimum=1.0
            ),
            harpy_power_dir=_optional(source, "HARPY_POWER_DIR", DEFAULT_HARPY_POWER_DIR),
            document_convert_timeout_seconds=_number(
                source,
                "DOCUMENT_CONVERT_TIMEOUT_SECONDS",
                DEFAULT_DOCUMENT_CONVERT_TIMEOUT_SECONDS,
                minimum=1.0,
            ),
            missions_webhook_secret=_optional(source, "HARPY_MISSIONS_WEBHOOK_SECRET", ""),
            missions_outbound_url=_optional(source, "HARPY_MISSIONS_OUTBOUND_URL", ""),
            missions_outbound_auth_header=_optional(
                source, "HARPY_MISSIONS_OUTBOUND_AUTH_HEADER", ""
            ),
            missions_outbound_auth_value=_optional(
                source, "HARPY_MISSIONS_OUTBOUND_AUTH_VALUE", ""
            ),
            missions_outbound_timeout_seconds=_number(
                source,
                "HARPY_MISSIONS_OUTBOUND_TIMEOUT_SECONDS",
                DEFAULT_MISSIONS_OUTBOUND_TIMEOUT_SECONDS,
                minimum=1.0,
            ),
            missions_debounce_seconds=_number(
                source,
                "HARPY_MISSIONS_DEBOUNCE_SECONDS",
                DEFAULT_MISSIONS_DEBOUNCE_SECONDS,
                minimum=0.0,
            ),
            missions_default_profile=_profile(
                source,
                "HARPY_MISSIONS_DEFAULT_PROFILE",
                DEFAULT_MISSIONS_DEFAULT_PROFILE,
            ),
            missions_scheduler_interval_seconds=_number(
                source,
                "HARPY_MISSIONS_SCHEDULER_INTERVAL_SECONDS",
                DEFAULT_MISSIONS_SCHEDULER_INTERVAL_SECONDS,
                minimum=1.0,
            ),
            missions_notification_language=_optional(
                source,
                "HARPY_MISSIONS_NOTIFICATION_LANGUAGE",
                DEFAULT_MISSIONS_NOTIFICATION_LANGUAGE,
            ),
            missions_display_timezone=_optional(
                source,
                "HARPY_MISSIONS_DISPLAY_TIMEZONE",
                DEFAULT_MISSIONS_DISPLAY_TIMEZONE,
            ),
            missions_owner_takeover_on_from_me=(
                _optional(source, "HARPY_MISSIONS_OWNER_TAKEOVER_ON_FROM_ME", "false").lower()
                in ("1", "true", "yes", "on")
            ),
            missions_followup_after_hours=_number(
                source,
                "HARPY_MISSIONS_FOLLOWUP_AFTER_HOURS",
                DEFAULT_MISSIONS_FOLLOWUP_AFTER_HOURS,
                minimum=0.0,
            ),
            missions_max_followups=_integer(
                source,
                "HARPY_MISSIONS_MAX_FOLLOWUPS",
                DEFAULT_MISSIONS_MAX_FOLLOWUPS,
                minimum=0,
            ),
            missions_default_followup_template=_optional(
                source,
                "HARPY_MISSIONS_DEFAULT_FOLLOWUP_TEMPLATE",
                DEFAULT_MISSIONS_DEFAULT_FOLLOWUP_TEMPLATE,
            ),
            missions_default_quiet_hours=_quiet_hours_spec(
                source,
                "HARPY_MISSIONS_DEFAULT_QUIET_HOURS",
                default_timezone=_optional(
                    source,
                    "HARPY_MISSIONS_DISPLAY_TIMEZONE",
                    DEFAULT_MISSIONS_DISPLAY_TIMEZONE,
                ),
            ),
            contact_notices_webhook_secret=_optional(
                source, "HARPY_CONTACT_NOTICES_WEBHOOK_SECRET", ""
            ),
            reply_drafts_ttl_seconds=_number(
                source,
                "HARPY_REPLY_DRAFTS_TTL_SECONDS",
                DEFAULT_REPLY_DRAFTS_TTL_SECONDS,
                minimum=1.0,
            ),
            mascot_sticker_set=_optional(
                source, "MASCOT_STICKER_SET", DEFAULT_MASCOT_STICKER_SET
            ),
            mascot_think_delay_seconds=_number(
                source,
                "MASCOT_THINK_DELAY_SECONDS",
                DEFAULT_MASCOT_THINK_DELAY_SECONDS,
                minimum=0.0,
            ),
            mascot_cooldown_seconds=_number(
                source,
                "MASCOT_COOLDOWN_SECONDS",
                DEFAULT_MASCOT_COOLDOWN_SECONDS,
                minimum=0.0,
            ),
            log_level=_optional(source, "LOG_LEVEL", "INFO").upper(),
        )


def _required(env: Mapping[str, str], name: str) -> str:
    value = (env.get(name) or "").strip()
    if not value:
        raise ConfigError(f"missing required environment variable: {name}")
    return value


def _optional(env: Mapping[str, str], name: str, default: str) -> str:
    value = (env.get(name) or "").strip()
    return value or default


def _number(
    env: Mapping[str, str],
    name: str,
    default: float,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number") from None
    if value != value or value in (float("inf"), float("-inf")):
        raise ConfigError(f"{name} must be a finite number")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be >= {minimum:g}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name} must be <= {maximum:g}")
    return value


def _integer(
    env: Mapping[str, str],
    name: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer") from None
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name} must be <= {maximum}")
    return value


def _profile(env: Mapping[str, str], name: str, default: str) -> str:
    value = (env.get(name) or "").strip() or default
    if value not in PROFILE_NAMES:
        raise ConfigError(f"{name} must be a valid profile name")
    return value


def _quiet_hours_spec(
    source: Mapping[str, str], name: str, *, default_timezone: str
) -> str:
    raw = _optional(source, name, "")
    if not raw:
        return ""
    from worker.missions import parse_quiet_hours_spec

    try:
        parse_quiet_hours_spec(raw, default_timezone=default_timezone)
    except ValueError as exc:
        raise ConfigError(f"{name} is invalid: {exc}") from None
    return raw
