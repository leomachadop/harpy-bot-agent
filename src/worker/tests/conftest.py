from __future__ import annotations

import json
from typing import Any

import pytest

from worker.config import Settings

BASE_ENV: dict[str, str] = {
    "AWS_REGION": "sa-east-1",
    "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE",
    "AWS_SECRET_ACCESS_KEY": "aws-secret-example-value",
    "SQS_QUEUE_URL": "https://sqs.sa-east-1.amazonaws.com/123456789012/harpy-bot-queue",
    "TELEGRAM_BOT_TOKEN": "123456:TELEGRAM-SECRET-TOKEN",
    "HERMES_ADMIN_API_KEY": "admin-key-0123456789abcdef",
    "HERMES_GUEST_API_KEY": "guest-key-0123456789abcdef",
    "HERMES_CASA_API_KEY": "casa-key-0123456789abcdef",
    "HERMES_PARTNER_API_KEY": "partner-key-0123456789abcdef",
}

ERROR_REPLY_TEXT = "friendly error reply"


@pytest.fixture
def settings(tmp_path) -> Settings:
    env = dict(BASE_ENV)
    env.update(
        {
            "TELEGRAM_SEND_INTERVAL_SECONDS": "0",
            "TYPING_INTERVAL_SECONDS": "0",
            "SQS_VISIBILITY_HEARTBEAT_SECONDS": "0",
            "WORKER_HEARTBEAT_PATH": str(tmp_path / "worker.heartbeat"),
            "ACTIVITY_FILE_PATH": str(tmp_path / "activity.heartbeat"),
            "WORKSPACES_ROOT": str(tmp_path / "workspaces"),
            "HERMES_SESSION_STATE_PATH": str(tmp_path / "hermes-sessions.json"),
            "ERROR_REPLY_TEXT": ERROR_REPLY_TEXT,
        }
    )
    return Settings.from_env(env)


def make_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "v": 1,
        "profile": "admin",
        "chat_id": 123456789,
        "chat_type": "private",
        "from_id": 123456789,
        "message_id": 200,
        "text": "user instruction here",
        "raw_update": {},
    }
    payload.update(overrides)
    return payload


def make_sqs_message(
    payload: dict[str, Any] | None = None,
    *,
    body: str | None = None,
    receive_count: int | None = 1,
    message_id: str = "sqs-msg-1",
    receipt_handle: str = "receipt-handle-1",
) -> dict[str, Any]:
    if body is None:
        body = json.dumps(payload if payload is not None else make_payload())
    message: dict[str, Any] = {
        "MessageId": message_id,
        "ReceiptHandle": receipt_handle,
        "Body": body,
    }
    if receive_count is not None:
        message["Attributes"] = {"ApproximateReceiveCount": str(receive_count)}
    return message
