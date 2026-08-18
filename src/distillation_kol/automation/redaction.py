"""Credential redaction shared by automation records and diagnostics."""

from __future__ import annotations

import re

_SENSITIVE_NAMES = (
    r"api[_-]?key|access[_-]?token|token|password|authorization|"
    r"set-cookie|cookie|sig(?:nature)?|credential|security[_-]?token"
)
_QUOTED_ASSIGNMENT_PATTERN = re.compile(
    rf"""(?ix)
    (?P<key_quote>["'])
    (?P<name>{_SENSITIVE_NAMES})
    (?P=key_quote)
    (?P<separator>\s*[:=]\s*)
    (?P<value_quote>["'])
    (?P<value>.*?)
    (?P=value_quote)
    """
)
_COOKIE_PATTERN = re.compile(
    r"(?im)\b(?P<name>set-cookie|cookie)(?P<separator>\s*[:=]\s*)[^\r\n]*"
)
_AUTHORIZATION_PATTERN = re.compile(
    r"(?im)\b(?P<name>authorization)"
    r"(?P<separator>\s*[:=]\s*)"
    r"(?P<credential>[^\r\n,;]+)"
)
_BEARER_PATTERN = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_SENSITIVE_ASSIGNMENT_PATTERN = re.compile(
    rf"(?i)\b(?P<name>{_SENSITIVE_NAMES})"
    r"(?P<separator>\s*[:=]\s*)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;&}\]]+)"
)


def redact_credentials(value: str) -> str:
    """Redact complete credential values while retaining surrounding error context."""
    redacted = _QUOTED_ASSIGNMENT_PATTERN.sub(_redact_quoted_assignment, value)
    redacted = _COOKIE_PATTERN.sub(_redact_assignment, redacted)
    redacted = _AUTHORIZATION_PATTERN.sub(_redact_assignment, redacted)
    redacted = _BEARER_PATTERN.sub("Bearer <redacted>", redacted)
    return _SENSITIVE_ASSIGNMENT_PATTERN.sub(_redact_assignment, redacted)


def _redact_quoted_assignment(match: re.Match[str]) -> str:
    return (
        f"{match.group('key_quote')}{match.group('name')}{match.group('key_quote')}"
        f"{match.group('separator')}"
        f"{match.group('value_quote')}<redacted>{match.group('value_quote')}"
    )


def _redact_assignment(match: re.Match[str]) -> str:
    return f"{match.group('name')}{match.group('separator')}<redacted>"


__all__ = ["redact_credentials"]
