import copy

import pytest
from starlette.testclient import TestClient

from powens_webhook.server import create_app
from powens_webhook.store import Store

from test_app import MTLS, SYNCED, post_synced, settings


def synced(balance_11=1234.5, wid=42, **acc_over):
    p = copy.deepcopy(SYNCED)
    p["id_webhook_data"] = wid
    p["connection"]["accounts"][0]["balance"] = balance_11
    p["connection"]["accounts"][0].update(acc_over)
    return p


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "state.db")


def rows(store, after=0):
    return store.balance_history(after, 5000)["rows"]


def test_first_sync_records_each_account(store):
    store.ingest("CONNECTION_SYNCED", synced(), 30)
    got = rows(store)
    assert [(r["id_account"], r["balance"], r["currency"], r["type"], r["disabled"]) for r in got] == [
        (11, 1234.5, "EUR", "checking", False),
        (12, 5000, "EUR", "pea", False),
    ]
    assert got[0]["seq"] < got[1]["seq"]
    assert got[0]["observed_at"].endswith("+00:00")


def test_identical_resync_writes_nothing(store):
    store.ingest("CONNECTION_SYNCED", synced(wid=1), 30)
    store.ingest("CONNECTION_SYNCED", synced(wid=2), 30)
    assert len(rows(store)) == 2


def test_balance_change_appends_a_row(store):
    store.ingest("CONNECTION_SYNCED", synced(wid=1), 30)
    store.ingest("CONNECTION_SYNCED", synced(900, wid=2), 30)
    got = rows(store)
    assert [(r["id_account"], r["balance"]) for r in got] == [(11, 1234.5), (12, 5000), (11, 900)]


@pytest.mark.parametrize("change", [{"type": "savings"}, {"currency": {"id": "USD"}}, {"disabled": True}])
def test_type_currency_or_disabled_change_appends_a_row(store, change):
    store.ingest("CONNECTION_SYNCED", synced(wid=1), 30)
    store.ingest("CONNECTION_SYNCED", synced(wid=2, **change), 30)
    assert len(rows(store)) == 3


def test_account_synced_records_too(store):
    store.ingest("ACCOUNT_SYNCED", {"id": 20, "balance": -150.0, "currency": "EUR", "type": "card"}, 30)
    assert [(r["id_account"], r["balance"]) for r in rows(store)] == [(20, -150.0)]


def test_account_disabled_appends_a_disabled_row(store):
    store.ingest("CONNECTION_SYNCED", synced(), 30)
    store.ingest("ACCOUNT_DISABLED", {"id_webhook_data": 50, "id": 11}, 30)
    last = rows(store)[-1]
    assert (last["id_account"], last["balance"], last["disabled"]) == (11, 1234.5, True)
    store.ingest("ACCOUNT_DISABLED", {"id_webhook_data": 51, "id": 11}, 30)
    assert len(rows(store)) == 3


def test_connection_deleted_keeps_history_and_disables(store):
    store.ingest("CONNECTION_SYNCED", synced(), 30)
    store.ingest("CONNECTION_DELETED", {"id_webhook_data": 60, "connection": {"id": 3}}, 30)
    got = rows(store)
    assert [(r["id_account"], r["disabled"]) for r in got] == [(11, False), (12, False), (11, True), (12, True)]


def test_seed_at_startup_for_accounts_without_history(tmp_path):
    path = tmp_path / "state.db"
    s = Store(path)
    s.ingest("CONNECTION_SYNCED", synced(), 30)
    with s._conn() as db:  # state written by a version without history
        db.execute("DELETE FROM balance_history")
    s2 = Store(path)
    assert [(r["id_account"], r["balance"]) for r in rows(s2)] == [(11, 1234.5), (12, 5000)]
    Store(path)
    assert len(rows(s2)) == 2


def test_cursor_paging(store):
    for i, bal in enumerate([1, 2, 3, 4]):
        store.ingest("CONNECTION_SYNCED", synced(bal, wid=i), 30)
    page = store.balance_history(0, 3)
    assert len(page["rows"]) == 3 and page["more"] is True
    assert page["next"] == page["rows"][-1]["seq"]
    rest = store.balance_history(page["next"], 3)
    assert [r["balance"] for r in rest["rows"]] == [3, 4] and rest["more"] is False
    assert store.balance_history(rest["next"], 3) == {"rows": [], "next": rest["next"], "more": False}


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(settings(tmp_path)))


def test_api_requires_mtls(client):
    assert client.get("/api/balances/history").status_code == 403


def test_api_returns_rows_after_cursor(client):
    post_synced(client)
    r = client.get("/api/balances/history", headers=MTLS)
    assert r.status_code == 200
    body = r.json()
    assert [x["id_account"] for x in body["rows"]] == [11, 12]
    assert body["more"] is False
    again = client.get(f"/api/balances/history?after={body['next']}", headers=MTLS).json()
    assert again["rows"] == [] and again["next"] == body["next"]


def test_api_limit_is_clamped(client):
    post_synced(client)
    assert len(client.get("/api/balances/history?limit=1", headers=MTLS).json()["rows"]) == 1
    assert len(client.get("/api/balances/history?limit=0", headers=MTLS).json()["rows"]) == 1
    assert client.get("/api/balances/history?limit=99999", headers=MTLS).status_code == 200


@pytest.mark.parametrize("q", ["after=x", "after=-1", "limit=abc", "after=1.5"])
def test_api_bad_params(client, q):
    assert client.get(f"/api/balances/history?{q}", headers=MTLS).status_code == 400
