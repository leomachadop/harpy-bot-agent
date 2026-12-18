"""Logging configuration with privacy-safe defaults.

Third-party HTTP/AWS clients are pinned to WARNING so request URLs (which
embed the Telegram bot token) and request headers are never logged.
"""

from __future__ import annotations

import logging
import sys

NOISY_LOGGERS: tuple[str, ...] = (
    "httpx",
    "httpcore",
    "h11",
    "urllib3",
    "botocore",
    "boto3",
    "s3transfer",
)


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
