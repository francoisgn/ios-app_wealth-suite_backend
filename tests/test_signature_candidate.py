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


def match(sig, endpoints=None, bodies=None):
    return signature.match(
        secret=SECRET,
        method="POST",
        endpoints=endpoints or {"path": PATH, "url": BASE + PATH},
        date=DATE,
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
    stale = signature.compute(SECRET, "POST", PATH, "2026-12-08T09:00:00Z", b"{}")
    assert match(stale) is None


def test_verify_still_answers_a_bool():
    sig = signature.compute(SECRET, "POST", PATH, DATE, b"{}")
    kw = {"secret": SECRET, "method": "POST", "date": DATE, "now": NOW, "max_skew_seconds": 300}
    assert signature.verify(endpoints=[PATH], bodies=[b"{}"], signature=sig, **kw) is True
    assert signature.verify(endpoints=[PATH], bodies=[b"{}"], signature="AAAA", **kw) is False


def secret_free(text):
    return "BOULANGERIE" not in text and "SALAIRE" not in text and SECRET not in text


def test_server_logs_the_matching_candidate_without_the_body(client, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, logger="powens_webhook")
    body = json.dumps(SYNCED).encode()
    assert client.post(PATH, content=body, headers=signed(PATH, body, endpoint=BASE + PATH)).status_code == 200
    line = next(r.getMessage() for r in caplog.records if "stored" in r.getMessage())
    assert "signature=url/raw" in line
    assert secret_free(caplog.text)


def test_server_logs_gunzipped_candidate(client, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, logger="powens_webhook")
    body = json.dumps(SYNCED).encode()
    headers = signed(PATH, body) | {"Content-Encoding": "gzip"}
    assert client.post(PATH, content=gzip.compress(body), headers=headers).status_code == 200
    assert any("signature=path/gunzipped" in r.getMessage() for r in caplog.records)
    assert secret_free(caplog.text)
