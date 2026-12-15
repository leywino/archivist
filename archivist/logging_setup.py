"""Logging configuration and secret redaction helpers.

Email bodies, OAuth tokens, API keys and passwords must never reach logs.
Callers log message IDs, categories and error categories — not content.
"""

from __future__ import annotations

import logging
import re
import sys

_SECRET_PATTERNS = (
    re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(r"(api[_-]?key=)[^&\s]+", re.IGNORECASE),
    re.compile(r"(password=)[^&\s]+", re.IGNORECASE),
    re.compile(r"(token=)[^&\s]+", re.IGNORECASE),
)


def redact(text: object, limit: int = 500) -> str:
    """Strip credential-shaped substrings and bound length."""
    value = str(text)
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub(r"\1<redacted>", value)
    if len(value) > limit:
        value = value[:limit] + "…"
    return value


def configure_logging(level: str = "INFO") -> None:
    numeric = getattr(logging, level.upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s %(levelname)-7s %(name)s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )
    )
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(numeric)
    # Third-party HTTP clients are noisy at INFO.
    for noisy in ("googleapiclient.discovery_cache", "urllib3", "google.auth"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"archivist.{name}")
