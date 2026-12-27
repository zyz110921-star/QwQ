"""Last-line-of-defence redaction for logs, errors and SSE payloads.

Secrets must never reach these channels in the first place.  This module is a
small safety net for API keys that might appear inside provider error text or
a traceback.
"""

from __future__ import annotations

import re
from typing import Any

_BEARER_RE = re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]{6,}")
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9._-]{8,}")
_API_KEY_RE = re.compile(
    r'(?i)(["\']?(?:x[-_])?api[_ -]?key["\']?\s*[:=]\s*["\']?)([^"\'\s,}]+)'
)
_AUTH_HEADER_RE = re.compile(
    r'(?i)((?:proxy-)?authorization["\']?\s*[:=]\s*["\']?)([^"\'\s,}]+)'
)


def redact_text(text: Any) -> str:
    value = "" if text is None else str(text)
    value = _BEARER_RE.sub(r"\1 ***", value)
    value = _API_KEY_RE.sub(r"\1***", value)
    value = _AUTH_HEADER_RE.sub(r"\1***", value)
    value = _SK_RE.sub("sk-***", value)
    return value


def redact_payload(value: Any) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            # key hints are intentionally public metadata, never secrets.
            if isinstance(key, str) and key.endswith(("hint", "key_hint")):
                result[key] = item
            elif isinstance(key, str) and key.lower() in {
                "api_key",
                "apikey",
                "x-api-key",
                "authorization",
                "proxy-authorization",
                "password",
            }:
                result[key] = "***"
            else:
                result[key] = redact_payload(item)
        return result
    if isinstance(value, list):
        return [redact_payload(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_payload(item) for item in value)
    if isinstance(value, str):
        return redact_text(value)
    return value
