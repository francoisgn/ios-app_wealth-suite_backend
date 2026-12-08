"""Powens webhook HMAC signature (BI-Signature / BI-Signature-Date headers).

Powens signs: BASE64(HMAC_SHA256(METHOD + "." + endpoint + "." + date + "." + body, secret_key))
(docs.powens.com, integration guide "Webhooks", section Authentication).

The docs do not say whether "endpoint" is the path or the full URL, nor whether a gzip body is signed
compressed or not: every candidate is tried, each with a constant-time comparison.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import Iterable, Mapping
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
            if hmac.compare_digest(compute(secret, method, endpoint, date, body), signature) and found is None:
                found = f"{e_name}/{b_name}"
    return found


def verify(
    *,
    secret: str,
    method: str,
    endpoints: Iterable[str],
    date: str | None,
    bodies: Iterable[bytes],
    signature: str | None,
    now: datetime,
    max_skew_seconds: int,
) -> bool:
    """True if the signature matches one (endpoint, body) candidate and the date is fresh."""
    return (
        match(
            secret=secret,
            method=method,
            endpoints={str(i): e for i, e in enumerate(endpoints)},
            date=date,
            bodies={str(i): b for i, b in enumerate(bodies)},
            signature=signature,
            now=now,
            max_skew_seconds=max_skew_seconds,
        )
        is not None
    )
