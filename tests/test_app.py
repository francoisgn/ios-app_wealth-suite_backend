import gzip
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from starlette.testclient import TestClient

from powens_webhook import signature
from powens_webhook.config import Settings
from powens_webhook.powens import PowensClient
from powens_webhook.server import create_app

SECRET = "test-secret"
BASE = "https://hooks.example.test"

SYNCED = {
    "id_webhook_data": 42,
    "user": {"id": 7},
    "connection": {
        "id": 3,
        "state": None,
        "last_update": "2026-12-06 10:00:00",
        "connector": {"name": "Banque Test"},
        "accounts": [
            {
                "id": 11,
                "name": "Compte courant",
                "type": "checking",
                "balance": 1234.5,
                "currency": {"id": "EUR"},
                "disabled": False,
                "transactions": [
                    {"id": 100, "date": "2026-12-01", "value": -12.3, "wording": "BOULANGERIE"},
                    {"id": 101, "date": "2026-12-03", "value": 2000, "wording": "SALAIRE"},
                ],
            },
            {
                "id": 12,
                "name": "PEA",
                "type": "pea",
                "balance": 5000,
                "currency": {"id": "EUR"},
                "investments": [{"id": 900, "label": "ETF World", "code": "FR0011869353", "valuation": 5000}],
            },
        ],
    },
}


def settings(tmp_path, **over):
    env = {
        "DATA_DIR": str(tmp_path),
        "PUBLIC_BASE_URL": BASE,  # read by nothing since #3; kept set: an old env must not re-enable the URL form
        "POWENS_DOMAIN": "demo-sandbox",
        "POWENS_CLIENT_ID": "cid",
        "POWENS_CLIENT_SECRET": "csecret",
        "POWENS_WEBHOOK_SECRET": SECRET,
    } | over
    return Settings.from_env(env)


def signed(path, body, *, date=None, endpoint=None, secret=SECRET):
    date = date or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    sig = signature.compute(secret, "POST", endpoint or path, date, body)
    return {"BI-Signature": sig, "BI-Signature-Date": date, "Content-Type": "application/json"}


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(settings(tmp_path)))


MTLS = {"X-Mtls-Subject": "CN=iphone"}


def post_synced(client, payload=SYNCED, **kw):
    path = "/webhook/CONNECTION_SYNCED"
    body = json.dumps(payload).encode()
    return client.post(path, content=body, headers=signed(path, body, **kw))


def test_signature_matches_documented_example():
    # string format from the Powens docs: METHOD.endpoint.date.payload
    date = "2022-06-27T11:08:52.577831Z"
    body = b'{"id": 1}'
    expected = signature.compute("k", "post", "/v1/webhook-listener", date, body)
    import base64
    import hashlib
    import hmac

    manual = base64.b64encode(
        hmac.new(b"k", b'POST./v1/webhook-listener.2022-06-27T11:08:52.577831Z.{"id": 1}', hashlib.sha256).digest()
    ).decode()
    assert expected == manual


def test_valid_webhook_is_stored_and_exposed(client):
    assert post_synced(client).status_code == 200
    summary = client.get("/api/summary", headers=MTLS).json()
    assert summary["net_worth"] == {"EUR": 6234.5}
    assert summary["accounts"] == 2
    assert summary["connections"][0]["connector"] == "Banque Test"
    tx = client.get("/api/transactions?since=2026-12-02", headers=MTLS).json()["transactions"]
    assert [t["id"] for t in tx] == [101]
    inv = client.get("/api/investments", headers=MTLS).json()["investments"]
    assert inv[0]["code"] == "FR0011869353"


def test_full_url_endpoint_is_refused(client):
    # #3: every real delivery signs the request path; a signature over the full URL is not Powens's form
    path = "/webhook/CONNECTION_SYNCED"
    body = json.dumps(SYNCED).encode()
    r = client.post(path, content=body, headers=signed(path, body, endpoint=BASE + path))
    assert r.status_code == 401
    assert client.post(path, content=body, headers=signed(path, body)).status_code == 200


def test_duplicate_delivery_is_idempotent(client):
    assert post_synced(client).status_code == 200
    assert post_synced(client).status_code == 200
    assert len(client.get("/api/transactions", headers=MTLS).json()["transactions"]) == 2


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"BI-Signature": "AAAA", "BI-Signature-Date": "2026-12-06T10:00:00Z"},
    ],
)
def test_bad_or_missing_signature_is_refused(client, headers):
    r = client.post("/webhook/CONNECTION_SYNCED", content=json.dumps(SYNCED).encode(), headers=headers)
    assert r.status_code == 401
    assert client.get("/api/accounts", headers=MTLS).json()["accounts"] == []


def test_wrong_secret_is_refused(client):
    assert post_synced(client, secret="other").status_code == 401


def test_stale_date_is_refused(client):
    old = (datetime.now(UTC) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    assert post_synced(client, date=old).status_code == 401


def test_tampered_body_is_refused(client):
    path = "/webhook/CONNECTION_SYNCED"
    body = json.dumps(SYNCED).encode()
    headers = signed(path, body)
    assert client.post(path, content=body.replace(b"1234.5", b"9999.9"), headers=headers).status_code == 401


def test_gzip_body_signed_compressed_or_not(client):
    path = "/webhook/CONNECTION_SYNCED"
    body = json.dumps(SYNCED).encode()
    gz = gzip.compress(body)
    for signed_bytes in (gz, body):
        headers = signed(path, signed_bytes) | {"Content-Encoding": "gzip"}
        assert client.post(path, content=gz, headers=headers).status_code == 200


def test_unconfigured_secret_fails_closed(tmp_path):
    c = TestClient(create_app(settings(tmp_path, POWENS_WEBHOOK_SECRET="")))
    assert post_synced(c).status_code == 503


def test_bad_event_name_is_404(client):
    assert client.post("/webhook/../etc", content=b"{}").status_code == 404
    assert client.post("/webhook/lower", content=b"{}").status_code == 404


def test_api_requires_mtls_header(client):
    for path in ("/api/summary", "/api/accounts", "/api/transactions", "/api/investments"):
        assert client.get(path).status_code == 403


def test_connection_deleted_wipes_its_data(client):
    post_synced(client)
    path = "/webhook/CONNECTION_DELETED"
    body = json.dumps({"id_webhook_data": 43, "id": 3}).encode()
    assert client.post(path, content=body, headers=signed(path, body)).status_code == 200
    assert client.get("/api/accounts", headers=MTLS).json()["accounts"] == []
    assert client.get("/api/transactions", headers=MTLS).json()["transactions"] == []


def test_transactions_query_validation(client):
    assert client.get("/api/transactions?since=yesterday", headers=MTLS).status_code == 400
    assert client.get("/api/transactions?limit=x", headers=MTLS).status_code == 400


def test_webview_url_uses_temporary_code(tmp_path):
    s = settings(tmp_path)
    s.user_file.write_text(json.dumps({"id_user": 7, "auth_token": "usertoken"}))

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/2.0/auth/token/code"
        assert request.headers["authorization"] == "Bearer usertoken"
        return httpx.Response(200, json={"code": "tmpcode"})

    powens = PowensClient(s, transport=httpx.MockTransport(handler))
    c = TestClient(create_app(s, powens))
    url = c.post("/api/webview/connect", headers=MTLS).json()["url"]
    assert url.startswith("https://webview.powens.com/fr/connect?")
    assert "code=tmpcode" in url and "domain=demo-sandbox.biapi.pro" in url and "usertoken" not in url


def test_init_user_stores_permanent_token_once(tmp_path):
    s = settings(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"client_id": "cid", "client_secret": "csecret"}
        return httpx.Response(200, json={"auth_token": "tok", "type": "permanent", "id_user": 7})

    p = PowensClient(s, transport=httpx.MockTransport(handler))
    assert p.init_user() == {"id_user": 7}
    assert oct(s.user_file.stat().st_mode & 0o777) == "0o600"
    with pytest.raises(Exception, match="already exists"):
        p.init_user()
