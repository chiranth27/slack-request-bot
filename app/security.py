"""Slack request signature verification.

Slack signs every request it sends us:
    X-Slack-Signature = "v0=" + HMAC_SHA256(signing_secret, "v0:{timestamp}:{raw_body}")

We recompute the HMAC and compare in constant time. The timestamp check
rejects requests older than MAX_AGE_SECONDS, so a captured request cannot be
replayed later. Replays *inside* that window are caught separately by
remembering signatures we've already accepted (see db.remember_signature).

Docs: https://api.slack.com/authentication/verifying-requests-from-slack
"""

import hashlib
import hmac
import time

MAX_AGE_SECONDS = 60 * 5


class SignatureError(Exception):
    """Raised when a request fails verification. The message is the reason."""


def compute_signature(signing_secret: str, timestamp: str, body: bytes) -> str:
    base = b"v0:" + timestamp.encode() + b":" + body
    digest = hmac.new(signing_secret.encode(), base, hashlib.sha256).hexdigest()
    return f"v0={digest}"


def verify_slack_signature(
    signing_secret: str,
    timestamp: str,
    signature: str,
    body: bytes,
    now: float | None = None,
    max_age: int = MAX_AGE_SECONDS,
) -> None:
    """Return None if the request is authentic, else raise SignatureError."""
    if not signing_secret:
        raise SignatureError("signing secret not configured")
    if not timestamp or not signature:
        raise SignatureError("missing signature headers")

    try:
        ts = int(timestamp)
    except ValueError as exc:
        raise SignatureError("malformed timestamp") from exc

    now = time.time() if now is None else now
    if abs(now - ts) > max_age:
        raise SignatureError("stale timestamp")

    expected = compute_signature(signing_secret, timestamp, body)
    if not hmac.compare_digest(expected, signature):
        raise SignatureError("signature mismatch")
