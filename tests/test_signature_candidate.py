"""#3: log which signature form matched, so the accepted forms can be pinned after the first real delivery."""

import gzip
import json
import logging
from datetime import UTC, datetime

import pytest
from test_app import BASE, SECRET, SYNCED, client, signed  # noqa: F401  (client is a fixture)

from powens_webhook import signature

PATH = "/webhook/CONNECTION_SYNCED"
NOW = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
DATE = "2026-12-08T10:00:00Z"


def match(sig, endpoints=None, bodies=None, date=DATE):
    return signature.match(
        secret=SECRET,
        method="POST",
        endpoints=endpoints or {"path": PATH, "url": BASE + PATH},
        date=date,
        bodies=bodies or {"raw": b"{}"},
        signature=sig,
        now=NOW,
        max_skew_seconds=300,
    )


@pytest.mark.parametrize(
    ("endpoint", "body", "expected"),
    [
        (PATH, b"raw", "path/raw"),
        (BASE + PATH, b"raw", "url/raw"),
        (PATH, b"plain", "path/gunzipped"),
        (BASE + PATH, b"plain", "url/gunzipped"),
    ],
)
def test_match_names_the_candidate(endpoint, body, expected):
    sig = signature.compute(SECRET, "POST", endpoint, DATE, body)
    assert match(sig, bodies={"raw": b"raw", "gunzipped": b"plain"}) == expected


def test_match_is_none_when_nothing_matches():
    assert match("AAAA") is None
    old = "2026-12-08T09:54:59Z"  # 301 s before NOW, correctly signed
    assert match(signature.compute(SECRET, "POST", PATH, old, b"{}"), date=old) is None
    edge = "2026-12-08T09:55:00Z"  # 300 s: still accepted
    assert match(signature.compute(SECRET, "POST", PATH, edge, b"{}"), date=edge) == "path/raw"


def test_non_ascii_signature_is_refused_not_an_error():
    assert match("é" * 44) is None


def test_every_candidate_is_computed_whatever_matches(monkeypatch):
    calls = []
    real = signature.compute
    monkeypatch.setattr(signature, "compute", lambda *a: calls.append(a) or real(*a))
    sig = real(SECRET, "POST", PATH, DATE, b"raw")
    assert match(sig, bodies={"raw": b"raw", "gunzipped": b"plain"}) == "path/raw"
    assert len(calls) == 4  # every candidate, no early exit


def webhook_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "powens_webhook"]


def test_server_logs_the_matching_candidate_without_the_body(client, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, logger="powens_webhook")
    body = json.dumps(SYNCED).encode()
    assert client.post(PATH, content=body, headers=signed(PATH, body)).status_code == 200
    assert webhook_lines(caplog) == ["webhook CONNECTION_SYNCED id=42 stored signature=path/raw"]
    caplog.clear()
    assert client.post(PATH, content=body, headers=signed(PATH, body)).status_code == 200
    assert webhook_lines(caplog) == ["webhook CONNECTION_SYNCED id=42 duplicate signature=path/raw"]


@pytest.mark.parametrize("gzipped", [False, True])
def test_full_url_form_is_refused_gzip_or_not(client, gzipped):  # noqa: F811
    body = json.dumps(SYNCED).encode()
    sent = gzip.compress(body) if gzipped else body
    for signed_body in {body, sent}:
        headers = signed(PATH, signed_body, endpoint=BASE + PATH)
        if gzipped:
            headers |= {"Content-Encoding": "gzip"}
        assert client.post(PATH, content=sent, headers=headers).status_code == 401


def test_gzip_body_signed_compressed_is_still_accepted(client, caplog):  # noqa: F811
    # #3: no gzip delivery seen yet, both body forms stay accepted until one is
    caplog.set_level(logging.INFO, logger="powens_webhook")
    sent = gzip.compress(json.dumps(SYNCED).encode())
    headers = signed(PATH, sent) | {"Content-Encoding": "gzip"}
    assert client.post(PATH, content=sent, headers=headers).status_code == 200
    assert webhook_lines(caplog) == ["webhook CONNECTION_SYNCED id=42 stored signature=path/raw"]


def test_server_logs_gunzipped_candidate(client, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, logger="powens_webhook")
    body = json.dumps(SYNCED).encode()
    headers = signed(PATH, body) | {"Content-Encoding": "gzip"}
    assert client.post(PATH, content=gzip.compress(body), headers=headers).status_code == 200
    assert webhook_lines(caplog) == ["webhook CONNECTION_SYNCED id=42 stored signature=path/gunzipped"]


@pytest.mark.parametrize("body", [b"not json", b"[1]"])
def test_signed_but_unusable_body_still_logs_the_candidate(client, caplog, body):  # noqa: F811
    caplog.set_level(logging.INFO, logger="powens_webhook")
    assert client.post(PATH, content=body, headers=signed(PATH, body)).status_code == 400
    assert webhook_lines(caplog) == ["webhook CONNECTION_SYNCED refused: bad json signature=path/raw"]


def test_refused_signature_logs_the_event_only(client, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, logger="powens_webhook")
    body = json.dumps(SYNCED).encode()
    headers = signed(PATH, body, secret="wrong")
    assert client.post(PATH, content=body, headers=headers).status_code == 401
    assert webhook_lines(caplog) == ["webhook CONNECTION_SYNCED refused: bad or missing signature"]


@pytest.mark.parametrize("bad", [b"\x1f\x8b\x08\x00", gzip.compress(b"{}")[:-6], b"\x1f\x8b" + b"x" * 20])
def test_corrupt_gzip_is_a_400_not_an_error(client, bad):  # noqa: F811
    headers = signed(PATH, bad) | {"Content-Encoding": "gzip"}
    assert client.post(PATH, content=bad, headers=headers).status_code == 400


def test_non_ascii_signature_header_is_a_401(client):  # noqa: F811
    body = b"{}"
    headers = signed(PATH, body) | {"BI-Signature": "\u00e9" * 44}
    r = client.post(PATH, content=body, headers={k: v.encode("latin-1") for k, v in headers.items()})
    assert r.status_code == 401
