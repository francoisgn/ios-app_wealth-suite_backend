"""#32: every insert, change and delete of a transaction reaches the phone through a cursor feed."""

import copy
import json
import sqlite3

import pytest
from starlette.testclient import TestClient
from test_app import MTLS, SYNCED, post_synced, settings

from powens_webhook.server import create_app
from powens_webhook.store import Store


def synced(wid, transactions=None, **acc_over):
    p = copy.deepcopy(SYNCED)
    p["id_webhook_data"] = wid
    if transactions is not None:
        p["connection"]["accounts"][0]["transactions"] = transactions
    p["connection"]["accounts"][0].update(acc_over)
    return p


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "state.db")


def feed(store, after=0, limit=5000):
    return store.transactions_feed(after, limit)


def ids(page):
    return [(r["id"], r["deleted"]) for r in page["rows"]]


def test_new_transactions_enter_the_feed_in_order(store):
    store.ingest("CONNECTION_SYNCED", synced(1), 30)
    page = feed(store)
    assert ids(page) == [(100, False), (101, False)]
    assert page["rows"][0] == {
        "seq": 1,
        "id": 100,
        "id_account": 11,
        "date": "2026-12-01",
        "value": -12.3,
        "wording": "BOULANGERIE",
        "type": None,
        "coming": False,
        "deleted": False,
    }
    assert page["next"] == 2 and page["more"] is False and page["latest"] == 2


def test_identical_resend_moves_nothing(store):
    store.ingest("CONNECTION_SYNCED", synced(1), 30)
    store.ingest("CONNECTION_SYNCED", synced(2), 30)
    assert [r["seq"] for r in feed(store)["rows"]] == [1, 2]


@pytest.mark.parametrize(
    "change",
    [{"value": -12.4}, {"date": "2026-12-02"}, {"wording": "BOULANGERIE DU COIN"}],
)
def test_a_changed_transaction_moves_to_the_end(store, change):
    store.ingest("CONNECTION_SYNCED", synced(1), 30)
    changed = [dict(SYNCED["connection"]["accounts"][0]["transactions"][0], **change)]
    store.ingest("CONNECTION_SYNCED", synced(2, changed), 30)
    page = feed(store)
    assert ids(page) == [(101, False), (100, False)]
    assert page["rows"][-1]["seq"] == 3
    assert feed(store, after=2)["rows"][0] | change == feed(store, after=2)["rows"][0]


def test_a_partial_resend_does_not_delete_the_others(store):
    # Powens sends only the transactions new or changed since the last sync
    store.ingest("CONNECTION_SYNCED", synced(1), 30)
    store.ingest(
        "CONNECTION_SYNCED", synced(2, [{"id": 102, "date": "2026-12-05", "value": -5, "wording": "CAFE"}]), 30
    )
    assert ids(feed(store)) == [(100, False), (101, False), (102, False)]


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("ACCOUNT_DISABLED", {"id_webhook_data": 9, "id": 11}),
        ("CONNECTION_DELETED", {"id_webhook_data": 9, "connection": {"id": 3}}),
    ],
)
def test_deleted_transactions_come_back_as_tombstones(store, event, payload):
    store.ingest("CONNECTION_SYNCED", synced(1), 30)
    store.ingest(event, payload, 30)
    page = feed(store)
    assert ids(page) == [(100, True), (101, True)]
    assert page["rows"][0] == {
        "seq": 3,
        "id": 100,
        "id_account": 11,
        "date": None,
        "value": None,
        "wording": None,
        "type": None,
        "coming": False,
        "deleted": True,
    }
    assert feed(store, after=2)["rows"] == page["rows"]


def test_a_tombstone_is_written_once_and_a_revived_transaction_comes_back(store):
    store.ingest("CONNECTION_SYNCED", synced(1), 30)
    store.ingest("CONNECTION_DELETED", {"id_webhook_data": 2, "connection": {"id": 3}}, 30)
    store.ingest("CONNECTION_DELETED", {"id_webhook_data": 3, "connection": {"id": 3}}, 30)
    assert [r["seq"] for r in feed(store)["rows"]] == [3, 4]
    store.ingest("CONNECTION_SYNCED", synced(4), 30)
    assert ids(feed(store)) == [(100, False), (101, False)]
    assert [r["seq"] for r in feed(store)["rows"]] == [5, 6]


def test_cursor_paging_and_latest(store):
    store.ingest("CONNECTION_SYNCED", synced(1), 30)
    first = feed(store, 0, 1)
    assert ids(first) == [(100, False)] and first["more"] is True and first["next"] == 1
    rest = feed(store, first["next"], 1)
    assert ids(rest) == [(101, False)] and rest["more"] is False
    end = feed(store, rest["next"], 1)
    assert end == {"rows": [], "next": 2, "more": False, "latest": 2}
    assert feed(store, 999, 10) == {"rows": [], "next": 999, "more": False, "latest": 2}


def test_seq_is_never_reused(store):
    store.ingest("CONNECTION_SYNCED", synced(1), 30)
    changed = [{"id": 101, "date": "2026-12-03", "value": 2100, "wording": "SALAIRE"}]
    store.ingest("CONNECTION_SYNCED", synced(2, changed), 30)
    store.ingest(
        "CONNECTION_SYNCED", synced(3, [{"id": 101, "date": "2026-12-03", "value": 2000, "wording": "SALAIRE"}]), 30
    )
    assert [r["seq"] for r in feed(store)["rows"]] == [1, 4]


def test_transactions_stored_before_the_feed_enter_it_once_in_date_order(tmp_path):
    path = tmp_path / "state.db"
    Store(path)
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE transaction_feed")
        for tid, date in [(7, "2026-11-30"), (5, "2026-12-02"), (6, "2026-11-30"), (8, None)]:
            db.execute(
                "INSERT INTO transactions (id, id_account, date, value, wording, raw) VALUES (?, 11, ?, -1, 'X', ?)",
                (tid, date, json.dumps({"id": tid})),
            )
    store = Store(path)
    assert [r["id"] for r in feed(store)["rows"]] == [8, 6, 7, 5]
    Store(path)
    assert len(feed(store)["rows"]) == 4


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(settings(tmp_path)))


def test_api_requires_mtls(client):
    assert client.get("/api/transactions/feed").status_code == 403


def test_api_feed(client):
    post_synced(client)
    body = client.get("/api/transactions/feed", headers=MTLS).json()
    assert [r["id"] for r in body["rows"]] == [100, 101]
    assert body["latest"] == 2
    again = client.get(f"/api/transactions/feed?after={body['next']}&limit=1", headers=MTLS).json()
    assert again == {"rows": [], "next": 2, "more": False, "latest": 2}


@pytest.mark.parametrize("q", ["after=x", "after=-1", "after=%201", "limit=0", "limit=5001", "limit=1.5"])
def test_api_bad_params(client, q):
    r = client.get(f"/api/transactions/feed?{q}", headers=MTLS)
    assert r.status_code == 400
    assert r.json() == {"error": "after must be 0 or more, limit 1 to 5000"}


def test_old_route_unchanged(client):
    post_synced(client)
    got = client.get("/api/transactions", headers=MTLS).json()["transactions"]
    assert [t["id"] for t in got] == [101, 100]
    # `type` is the one additive field (#18)
    assert set(got[0]) == {"id", "id_account", "date", "value", "wording", "type"}


def test_a_revived_transaction_without_date_value_or_wording_still_comes_back(store):
    blank = [{"id": 200}]
    store.ingest("CONNECTION_SYNCED", synced(1, blank), 30)
    store.ingest("ACCOUNT_DISABLED", {"id_webhook_data": 2, "id": 11}, 30)
    store.ingest("CONNECTION_SYNCED", synced(3, blank), 30)
    assert ids(feed(store)) == [(200, False)]


def test_a_transaction_moving_to_another_account_moves_in_the_feed(store):
    store.ingest("CONNECTION_SYNCED", synced(1), 30)
    store.ingest(
        "ACCOUNT_SYNCED",
        {
            "id_webhook_data": 2,
            "id": 20,
            "transactions": [{"id": 100, "date": "2026-12-01", "value": -12.3, "wording": "BOULANGERIE"}],
        },
        30,
    )
    page = feed(store)
    assert [(r["id"], r["id_account"]) for r in page["rows"]] == [(101, 11), (100, 20)]


def test_ids_deleted_then_reappearing_under_another_account_come_back_live(store):
    store.ingest("CONNECTION_SYNCED", synced(1), 30)
    store.ingest("CONNECTION_DELETED", {"id_webhook_data": 2, "connection": {"id": 3}}, 30)
    store.ingest("CONNECTION_SYNCED", synced(3, id=21), 30)
    page = feed(store)
    assert [(r["id"], r["id_account"], r["deleted"]) for r in page["rows"]] == [(100, 21, False), (101, 21, False)]
