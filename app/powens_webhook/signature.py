"""Powens webhook HMAC signature (BI-Signature / BI-Signature-Date headers).

Powens signs: BASE64(HMAC_SHA256(METHOD + "." + endpoint + "." + date + "." + body, secret_key))
(docs.powens.com, integration guide "Webhooks", section Authentication).

The docs do not say whether "endpoint" is the path or the full URL, nor whether a gzip body is signed
compressed or not. Real deliveries sign the path (#3): the server passes only that endpoint. Every candidate it
passes is tried, each with a constant-time comparison.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import Mapping
from datetime import UTC, datetime


def compute(secret: str, method: str, endpoint: str, date: str, body: bytes) -> str:
    message = f"{method.upper()}.{endpoint}.{date}.".encode() + body
    digest = hmac.new(secret.encode(), message, hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def parse_date(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def match(
    *,
    secret: str,
    method: str,
    endpoints: Mapping[str, str],
    date: str | None,
    bodies: Mapping[str, bytes],
    signature: str | None,
    now: datetime,
    max_skew_seconds: int,
) -> str | None:
    """Name ("<endpoint>/<body>") of the candidate the signature matches, or None (bad or stale).

    Logged at each delivery (#3) so that, once the real form is known, only that one is accepted.
    """
    if not secret or not signature or not date:
        return None
    signed_at = parse_date(date)
    if signed_at is None or abs((now - signed_at).total_seconds()) > max_skew_seconds:
        return None
    found = None
    for e_name, endpoint in endpoints.items():
        for b_name, body in bodies.items():
            # no early exit: same work whatever candidate matches
            # bytes: compare_digest raises on non-ASCII str, and a header can carry any latin-1 character
            ok = hmac.compare_digest(compute(secret, method, endpoint, date, body).encode(), signature.encode())
            if ok and found is None:
                found = f"{e_name}/{b_name}"
    return found


def refusal(*, date: str | None, signature: str | None, now: datetime, max_skew_seconds: int) -> str:
    """Why `match` found nothing, for the log (#53): a fixed phrase, never the signature, the date or the body."""
    if not signature:
        return "missing BI-Signature"
    if not date:
        return "missing BI-Signature-Date"
    signed_at = parse_date(date)
    if signed_at is None:
        return "unreadable date"
    if abs((now - signed_at).total_seconds()) > max_skew_seconds:
        return "stale date"
    return "HMAC mismatch"
