"""Structured logging with secret redaction."""

from __future__ import annotations

import json
import logging
import re
import sys
from typing import Any

# Matched as substrings, so ``paystack_secret_key`` and ``x-paystack-signature``
# are caught by the same rule as ``secret``. Redacting on exact key names misses
# exactly the fields that matter.
REDACT_FRAGMENTS = (
    "password",
    "token",
    "secret",
    "authorization",
    "signature",
    "cookie",
    "api_key",
    "apikey",
    "private_key",
    "credential",
    "bvn",
    "nin",
    "otp",
    "cvv",
    "card",
    "account_number",
    "phone",
)

# Values that must never reach a log line even inside a free-text message.
_SENSITIVE_VALUE = re.compile(
    r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]{8,}|\b(sk|pk|whsec|re)_[A-Za-z0-9_\-]{8,}"
)


def _mask_match(match: re.Match[str]) -> str:
    prefix = f"{match.group(1)} " if match.group(1) else ""
    return f"{prefix}***"


def _is_sensitive(key: object) -> bool:
    name = str(key).lower()
    return any(fragment in name for fragment in REDACT_FRAGMENTS)


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: ("***" if _is_sensitive(key) else _redact(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact(item) for item in value)
    if isinstance(value, str):
        return _SENSITIVE_VALUE.sub(_mask_match, value)
    return value


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "level": record.levelname,
            "logger": record.name,
            # The message is scrubbed too: a token pasted into an f-string is
            # still a leaked token.
            "message": _redact(record.getMessage()),
        }
        extra = getattr(record, "extra_fields", None)
        if extra:
            payload.update(_redact(extra))
        if record.exc_info:
            payload["exc_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
        return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    for noisy in ("uvicorn.access", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
