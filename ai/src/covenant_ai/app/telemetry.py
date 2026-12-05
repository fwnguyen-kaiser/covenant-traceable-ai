"""Structured, redacted security telemetry for authentication, authz, integrity, egress, and CSP events."""
from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

SECURITY_LOGGER = logging.getLogger("covenant.security")

ALLOWED_TELEMETRY_KEYS = frozenset({
    "actor_id",
    "case_id",
    "run_id",
    "target_user_id",
    "method",
    "path",
    "status_code",
    "reason_code",
    "violated_directive",
    "effective_directive",
    "blocked_origin",
    "document_path",
    "host",
    "scheme",
    "digest_prefix",
    "client_version",
    "attempt_count",
    "retry_after_s",
    "scope_type",
    "recovery_status",
    "action",
})

_REDACT_DSN_RE = re.compile(r"postgres(?:ql)?(?:\+psycopg)?://[^\s,;\"')\]>]+", re.IGNORECASE)
_REDACT_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def new_correlation_id() -> str:
    """Return a short non-sensitive request/operation correlation identifier."""
    return uuid4().hex[:16]


def _sanitize_scalar(value: Any) -> str | int | bool | None:
    if value is None:
        return None
    if isinstance(value, (bool, int)):
        return value
    cleaned = _CONTROL_RE.sub(" ", str(value)).strip()
    cleaned = _REDACT_DSN_RE.sub("[redacted-dsn]", cleaned)
    cleaned = _REDACT_EMAIL_RE.sub("[redacted-email]", cleaned)
    return cleaned[:160]


def sanitize_telemetry_fields(fields: dict[str, Any]) -> dict[str, str | int | bool]:
    """Filter strictly to non-sensitive allowlisted metadata keys."""
    out: dict[str, str | int | bool] = {}
    for k, v in fields.items():
        if k not in ALLOWED_TELEMETRY_KEYS or v is None:
            continue
        sanitized = _sanitize_scalar(v)
        if sanitized is not None and sanitized != "":
            out[k] = sanitized
    return out


def emit_security_event(
    event: str,
    *,
    outcome: str,
    correlation_id: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Emit a redacted structured JSON security event and return the recorded payload."""
    payload: dict[str, Any] = {
        "ts": datetime.now(UTC).isoformat(),
        "event": _sanitize_scalar(event) or "security_event",
        "outcome": _sanitize_scalar(outcome) or "unknown",
        "correlation_id": _sanitize_scalar(correlation_id) or new_correlation_id(),
        **sanitize_telemetry_fields(fields),
    }
    line = json.dumps(payload, sort_keys=True, ensure_ascii=True)
    if str(outcome).lower() in {"denied", "throttled", "failed", "blocked"}:
        SECURITY_LOGGER.warning("%s", line)
    else:
        SECURITY_LOGGER.info("%s", line)
    return payload
