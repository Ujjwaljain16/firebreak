"""Mask secret-shaped text before telemetry reaches a model or an evidence record.

Patterns, not certainty: this catches common credential shapes in log lines and attributes.
Trace and span IDs are left alone because they are evidence, not secrets.
"""

import re

_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # Bearer first: "Authorization: Bearer <token>" must lose the token, not the word "Bearer"
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [REDACTED]"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|token|secret|password|passwd|authorization)"
            r"(\s*[=:]\s*)(?!\[REDACTED\]|Bearer \[REDACTED\])([^\s,;]+)"
        ),
        r"\1\2[REDACTED]",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[REDACTED]"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[EMAIL]"),
)


def redact(text: str) -> str:
    for pattern, replacement in _RULES:
        text = pattern.sub(replacement, text)
    return text
