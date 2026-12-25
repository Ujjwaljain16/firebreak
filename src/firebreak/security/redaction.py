"""Mask secret-shaped text before telemetry reaches a model or an evidence record (D-107).

Patterns, not certainty: this catches common credential shapes in log lines and attributes.
Trace and span IDs, UUIDs and content hashes are left alone because they are evidence, not
secrets: they are single-case hex, which the high-entropy rule never matches.
"""

import math
import re
from collections import Counter

_KEYS = (
    r"api[_-]?key|(?:secret[_-]?)?access[_-]?key|access[_-]?token|refresh[_-]?token|token|"
    r"client[_-]?secret|secret|password|passwd|pwd|private[_-]?key|credentials?|session|"
    r"authorization"
)

_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # Whole blocks first, so no later rule leaves half a key behind
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
            re.DOTALL,
        ),
        "[PRIVATE KEY]",
    ),
    # Bearer before key=value: "Authorization: Bearer <token>" must lose the token, not "Bearer"
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"), "[JWT]"),
    # The key may carry a prefix (DB_PASSWORD) or sit in quotes (JSON, plain or escaped); the
    # value may be quoted, with spaces in it, or an auth scheme followed by its credential
    (
        re.compile(
            rf"""(?ix)(?<![a-z0-9])({_KEYS})(\\?["']?\s*[=:]\s*)
            (?!\[REDACTED\]|Bearer\ \[REDACTED\]|\[JWT\])
            (?: \\"(?:(?!\\").)*(?:\\"|\Z)
              | "(?:[^"\\]|\\.)*(?:"|\Z)
              | '(?:[^'\\]|\\.)*(?:'|\Z)
              | (?:Basic|Digest|Negotiate|Token)\s+[^\s,;]+
              | [^\s,;]+ )"""
        ),
        r"\1\2[REDACTED]",
    ),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), "[REDACTED]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"), "[REDACTED]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}"), "[REDACTED]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), "[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[REDACTED]"),
    # Credentials in a URL: scheme://user:password@host keeps the scheme and host
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s:/@]*:[^\s@/]+@"), r"\1[REDACTED]@"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[EMAIL]"),
)

# 13 to 19 digits, optionally grouped by spaces or dashes; real card numbers start with 3-6
_CARD = re.compile(r"\b[3-6]\d{3}(?:[ -]?\d){9,15}\b")
_TOKEN = re.compile(r"[A-Za-z0-9+/_=-]{32,}")


def _luhn(digits: str) -> bool:
    total = 0
    for i, d in enumerate(reversed(digits)):
        n = int(d) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def _card(match: re.Match[str]) -> str:
    digits = re.sub(r"[ -]", "", match.group())
    return "[CARD]" if 13 <= len(digits) <= 19 and _luhn(digits) else match.group()


def _entropy(text: str) -> float:
    counts = Counter(text)
    return -sum(c / len(text) * math.log2(c / len(text)) for c in counts.values())


def _random_token(match: re.Match[str]) -> str:
    """A long mixed-case token with digits, as random as a generated key is."""
    token = match.group()
    mixed = (
        any(c.islower() for c in token)
        and any(c.isupper() for c in token)
        and any(c.isdigit() for c in token)
    )
    return "[REDACTED]" if mixed and _entropy(token) >= 4.0 else token


def redact(text: str) -> str:
    for pattern, replacement in _RULES:
        text = pattern.sub(replacement, text)
    text = _CARD.sub(_card, text)
    return _TOKEN.sub(_random_token, text)
