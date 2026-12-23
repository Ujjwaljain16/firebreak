"""Alert webhook signing: an HMAC-SHA256 over "<timestamp>." + body, as the API checks it."""

import hashlib
import hmac
import time


def signature(secret: str, stamp: str, body: bytes) -> str:
    digest = hmac.new(secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def signed_headers(secret: str, body: bytes, now: float | None = None) -> dict[str, str]:
    stamp = str(int(time.time() if now is None else now))
    return {
        "X-Firebreak-Timestamp": stamp,
        "X-Firebreak-Signature": signature(secret, stamp, body),
        "Content-Type": "application/json",
    }
