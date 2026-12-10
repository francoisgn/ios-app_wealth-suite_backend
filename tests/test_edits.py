"""#11: write API for the phone's edits (local-first), first fields: account owner and share (#4)."""

import json

import pytest
from starlette.testclient import TestClient
from test_app import MTLS, SYNCED, settings

from powens_webhook.server import create_app
from powens_webhook.store import Store

MADE = "2026-12-08T09:00:00+00:00"


def edit(eid, field="assignment", value="me", item=11, op="set", kind="account", made_at=MADE):
    e = {"id": eid, "kind": kind, "item": item, "field": field, "op": op, "made_at": made_at}
    if op == "set":
        e["value"] = assign(value) if field == "assignment" and isinstance(value, str) else value
    return e


def assign(owner, share=None):
    return {"owner": owner, "share": {"me": 100, "partner": 0}.get(owner, 50) if share is None else share}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "state.db")
    s.ingest("CONNECTION_SYNCED", SYNCED, 30)
    return s


def feed(store, after=0):
    return store.user_data(after, 1000)["rows"]


def current(store):
    return {(r["kind"], r["item"], r["field"]): (r["value"], r["source"]) for r in feed(store)}


def test_set_is_applied_and_served(store):
    res = store.apply_edits([edit("e1"), edit("e2", value=assign("joint", 50))])
    assert [(r["id"], r["status"]) for r in res] == [("e1", "applied"), ("e2", "applied")]
    assert len(feed(store)) == 1
    assert current(store) == {
        ("account", 11, "assignment"): (assign("joint", 50), "iphone"),
    }
    assert feed(store)[0]["updated_at"].endswith("+00:00")


def test_replay_is_a_no_op(store):
    store.apply_edits([edit("e1")])
    before = store.user_data(0, 1000)
    res = store.apply_edits([edit("e1")])
    assert res == [{"id": "e1", "status": "duplicate"}]
    assert store.user_data(0, 1000) == before


def test_batch_is_applied_in_order(store):
    store.apply_edits([edit("e1", value="me"), edit("e2", value="joint")])
    assert current(store)[("account", 11, "assignment")] == (assign("joint"), "iphone")


def test_each_change_gets_a_new_seq_and_a_trace(store):
    store.apply_edits([edit("e1", value="me")])
    first = feed(store)[0]["seq"]
    store.apply_edits([edit("e2", value="partner")])
    rows = feed(store)
    assert len(rows) == 1 and rows[0]["seq"] > first
    log = store.edit_log()
    assert [(x["edit_id"], x["old_value"], x["new_value"], x["actor"], x["source"], x["made_at"]) for x in log] == [
        ("e1", None, assign("me"), "iphone", "iphone", MADE),
        ("e2", assign("me"), assign("partner"), "iphone", "iphone", MADE),
    ]


def test_iphone_wins_over_another_source_and_the_trace_keeps_it(store):
    # a value written by another source (a host rule, #4) before the phone's offline edit arrives
    with store._conn() as db:
        db.execute("INSERT INTO user_data_seq DEFAULT VALUES")
        db.execute(
            "INSERT INTO user_data (kind, item, field, value, source, updated_at, seq)"
            " VALUES ('account', '11', 'assignment', ?, 'rule', ?, 1)",
            (json.dumps(assign("partner")), MADE),
        )
    store.apply_edits([edit("e1", value="me")])
    assert current(store)[("account", 11, "assignment")] == (assign("me"), "iphone")
    last = store.edit_log()[-1]
    assert (last["old_value"], last["old_source"], last["new_value"], last["source"]) == (
        assign("partner"),
        "rule",
        assign("me"),
        "iphone",
    )


def test_same_number_as_float_is_not_a_change(store):
    store.apply_edits([edit("e1", value=assign("joint", 50))])
    store.apply_edits([edit("e2", value=assign("joint", 50.0))])
    assert len(store.edit_log()) == 1 and feed(store)[0]["value"] == assign("joint", 50)


def test_id_reused_with_other_content_is_rejected(store):
    store.apply_edits([edit("e1", value="me")])
    assert store.apply_edits([edit("e1", value="partner")]) == [
        {"id": "e1", "status": "rejected", "reason": "id already used for another edit"}
    ]
    assert current(store)[("account", 11, "assignment")] == (assign("me"), "iphone")


def test_same_value_again_changes_nothing(store):
    store.apply_edits([edit("e1")])
    seq = feed(store)[0]["seq"]
    assert store.apply_edits([edit("e2")]) == [{"id": "e2", "status": "applied"}]
    assert feed(store)[0]["seq"] == seq and len(store.edit_log()) == 1


def test_clear_unpins(store):
    store.apply_edits([edit("e1"), edit("e2", op="clear")])
    assert current(store)[("account", 11, "assignment")] == (None, None)
    last = store.edit_log()[-1]
    assert (last["new_value"], last["source"], last["actor"], last["old_source"]) == (None, None, "iphone", "iphone")


def test_clear_of_nothing_writes_nothing(store):
    assert store.apply_edits([edit("e1", op="clear")]) == [{"id": "e1", "status": "applied"}]
    assert feed(store) == [] and store.edit_log() == []


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        ({"item": 999}, "unknown item"),
        ({"item": "11"}, "unknown item"),
        ({"kind": "budget"}, "unknown kind or field"),
        ({"field": "name"}, "unknown kind or field"),
        ({"value": "boss"}, "bad value"),
        ({"value": {"owner": "joint", "share": 101}}, "bad value"),
        ({"value": {"owner": "joint", "share": -1}}, "bad value"),
        ({"value": {"owner": "joint", "share": True}}, "bad value"),
        ({"value": {"owner": "joint", "share": "50"}}, "bad value"),
        ({"value": {"owner": "me", "share": 50}}, "share does not match owner"),
        ({"value": {"owner": "partner", "share": 100}}, "share does not match owner"),
        ({"value": {"owner": "joint", "share": 100}}, "share does not match owner"),
        ({"value": {"owner": "joint", "share": 0}}, "share does not match owner"),
        ({"value": {"owner": "joint"}}, "missing key"),
        ({"value": {"owner": "me", "share": 100, "note": "x"}}, "unknown key"),
        ({"value": ["me"]}, "bad value"),
        ({"op": "delete"}, "bad op"),
        ({"made_at": "yesterday"}, "bad made_at"),
        ({"made_at": "2026-12-08T09:00:00"}, "bad made_at"),
        ({"made_at": "20261208T09+00"}, "bad made_at"),
        ({"made_at": "9999-12-31T00:00:00+00:00"}, "bad made_at"),
        ({"item": True}, "unknown item"),
        ({"item": 2**63}, "unknown item"),
        ({"item": 10**30}, "unknown item"),
        ({"item": [11]}, "unknown item"),
        ({"kind": []}, "unknown kind or field"),
        ({"kind": {}}, "unknown kind or field"),
        ({"field": ["owner"]}, "unknown kind or field"),
        ({"op": []}, "bad op"),
    ],
)
def test_bad_edit_is_rejected_and_the_rest_applied(store, bad, reason):
    res = store.apply_edits([edit("bad") | bad, edit("ok", value="joint")])
    assert res == [{"id": "bad", "status": "rejected", "reason": reason}, {"id": "ok", "status": "applied"}]
    assert current(store) == {("account", 11, "assignment"): (assign("joint"), "iphone")}


def test_rejected_edit_is_not_remembered(store):
    store.apply_edits([edit("e1", item=20)])
    store.ingest("ACCOUNT_SYNCED", {"id": 20, "balance": 1.0, "currency": "EUR"}, 30)
    assert store.apply_edits([edit("e1", item=20)]) == [{"id": "e1", "status": "applied"}]


def test_value_survives_account_resync_and_deletion(store):
    store.apply_edits([edit("e1")])
    store.ingest("CONNECTION_SYNCED", SYNCED | {"id_webhook_data": 43}, 30)
    store.ingest("CONNECTION_DELETED", {"id_webhook_data": 44, "connection": {"id": 3}}, 30)
    assert current(store)[("account", 11, "assignment")] == (assign("me"), "iphone")


def test_feed_paging(store):
    store.apply_edits([edit(f"e{i}", item=11, value=assign("joint", i + 1)) for i in range(3)] + [edit("o", item=12)])
    page = store.user_data(0, 1)
    assert len(page["rows"]) == 1 and page["more"] is True and page["latest"] == feed(store)[-1]["seq"]
    rest = store.user_data(page["next"], 10)
    assert [r["item"] for r in rest["rows"]] == [12] and rest["more"] is False
    full = store.user_data(0, 2)  # exactly a full page: nothing more
    assert len(full["rows"]) == 2 and full["more"] is False


# --- HTTP


@pytest.fixture
def client(tmp_path):
    c = TestClient(create_app(settings(tmp_path)))
    Store(tmp_path / "powens.sqlite3").ingest("CONNECTION_SYNCED", SYNCED, 30)
    return c


@pytest.mark.parametrize(("method", "path"), [("post", "/api/edits"), ("get", "/api/user-data")])
def test_api_requires_mtls(client, method, path):
    assert getattr(client, method)(path).status_code == 403


def test_api_round_trip(client):
    r = client.post("/api/edits", json={"edits": [edit("e1"), edit("e2", item=999)]}, headers=MTLS)
    assert r.status_code == 200
    assert [x["status"] for x in r.json()["results"]] == ["applied", "rejected"]
    data = client.get("/api/user-data", headers=MTLS).json()
    assert [(x["item"], x["field"], x["value"]) for x in data["rows"]] == [(11, "assignment", assign("me"))]
    assert set(data) == {"rows", "next", "more", "latest"}


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b'{"edits": {}}',
        b'{"edits": [1]}',
        b'{"edits": [{"id": "x", "kind": "account"}]}',
        b"[" * 200000,
    ],
)
def test_api_malformed_batch_or_edit(client, body):
    r = client.post("/api/edits", content=body, headers=MTLS | {"Content-Type": "application/json"})
    if body.startswith(b'{"edits": [{'):
        assert r.status_code == 200 and r.json()["results"][0]["status"] == "rejected"
    else:
        assert r.status_code == 400


def test_api_bad_edit_ids(client):
    for bad in ["", "x" * 65, "a b", 7, None]:
        r = client.post("/api/edits", json={"edits": [edit(bad)]}, headers=MTLS)
        assert r.status_code == 400, bad


def test_api_batch_too_large(client):
    edits = [edit(f"e{i}") for i in range(501)]
    assert client.post("/api/edits", json={"edits": edits}, headers=MTLS).status_code == 413


@pytest.mark.parametrize("q", ["after=x", "after=-1", "limit=0", "limit=5001"])
def test_api_feed_bad_params(client, q):
    assert client.get(f"/api/user-data?{q}", headers=MTLS).status_code == 400


def test_api_body_too_large(client):
    big = {"edits": [edit("e1", value="x" * (1024 * 1024))]}
    assert client.post("/api/edits", json=big, headers=MTLS).status_code == 413


def test_bool_item_is_not_account_1(store):
    store.ingest("ACCOUNT_SYNCED", {"id": 1, "balance": 1.0, "currency": "EUR"}, 30)
    assert store.apply_edits([edit("e1", item=True)])[0]["reason"] == "unknown item"
