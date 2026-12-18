"""Logging configuration with privacy-safe defaults.

Third-party HTTP/AWS clients are pinned to WARNING so request URLs (which
embed the Telegram bot token) and request headers are never logged.
"""

from __future__ import annotations

import logging
import sys
from typing import Any

NOISY_LOGGERS: tuple[str, ...] = (
    "httpx",
    "httpcore",
    "h11",
    "urllib3",
    "botocore",
    "boto3",
    "s3transfer",
)


def error_status_code(exc: BaseException) -> Any:
    """Safe status code for logs: HTTP status from our errors or botocore ClientError."""
    value = getattr(exc, "status_code", None)
    if value is not None:
        return value
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        metadata = response.get("ResponseMetadata")
        if isinstance(metadata, dict) and metadata.get("HTTPStatusCode") is not None:
            return metadata["HTTPStatusCode"]
    return "-"


def configure_logging(level: str = "INFO") -> None:
    """Configure root logging once and silence noisy third-party loggers."""
    numeric = getattr(logging, (level or "INFO").upper(), logging.INFO)
    if not isinstance(numeric, int):
        numeric = logging.INFO
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
        )
        root.addHandler(handler)
    root.setLevel(numeric)
    for name in NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
