"""Only the configured Powens user's data is served and counted (#54).

The store may hold rows of another Powens user (the user was recreated: 3 -> 4). Each row is tied to its user through
`connections.id_user` (`CONNECTION_SYNCED` carries it as `user.id`, see `_on_connection_synced`); accounts link through
`id_connection`, transactions, positions and histories through `id_account`.
"""

import copy
import json

import httpx
import pytest
from starlette.testclient import TestClient
from test_app import MTLS, SYNCED, settings, signed
from test_edits import assign, edit

from powens_webhook.powens import PowensClient
from powens_webhook.server import create_app
from powens_webhook.store import Store

CURRENT, OLD = 7, 3


def user_payload(user, conn, acc_base, wid):
    """SYNCED of another connection: ids shifted so that nothing collides, distinct balances."""
    p = copy.deepcopy(SYNCED)
    p["id_webhook_data"] = wid
    p["user"] = {"id": user}
    p["connection"]["id"] = conn
    for i, acc in enumerate(p["connection"]["accounts"]):
        acc["id"], acc["id_connection"] = acc_base + i, conn
        acc["balance"] = 1000 + i
        for j, tr in enumerate(acc.get("transactions", [])):
            tr["id"] = acc_base * 100 + i * 10 + j
        for inv in acc.get("investments", []):
            inv["id"] = acc_base * 100 + 50 + i
            inv["id_account"] = acc["id"]
    return p


@pytest.fixture
def db_path(tmp_path):
    """A store holding user 7 (connection 3, accounts 11, 12) and user 3 (connection 2, accounts 21, 22)."""
    path = tmp_path / "state.db"
    plain = Store(path)
    plain.ingest("CONNECTION_SYNCED", SYNCED, 30)
    plain.ingest("CONNECTION_SYNCED", user_payload(OLD, 2, 21, 43), 30)
    return path


@pytest.fixture
def store(db_path):
    return Store(db_path, current_user=lambda: CURRENT)


def test_fixture_really_holds_two_users(db_path):
    plain = Store(db_path)
    assert {a["id"] for a in plain.accounts()} == {11, 12, 21, 22}


def test_accounts_only_of_the_current_user(store):
    assert {a["id"] for a in store.accounts()} == {11, 12}


def test_summary_counts_only_the_current_user(store):
    s = store.summary()
    assert s["accounts"] == 2
    assert s["net_worth"] == {"EUR": 6234.5}


def test_connections_only_of_the_current_user(store):
    assert [c["id"] for c in store.connections()] == [3]


def test_transactions_only_of_the_current_user(store):
    assert {t["id_account"] for t in store.transactions(None, None, 100)} == {11}
    assert store.transactions(None, 21, 100) == []


def test_investments_only_of_the_current_user(store):
    assert {i["id_account"] for i in store.investments()} == {12}


def test_feeds_only_of_the_current_user(store):
    assert {r["id_account"] for r in store.transactions_feed(0, 5000)["rows"]} == {11}
    assert {r["id_account"] for r in store.balance_history(0, 5000)["rows"]} == {11, 12}
    assert {r["id_account"] for r in store.investment_history(0, 5000)["rows"]} == {12}


def test_feed_paging_skips_the_other_user_without_losing_rows(store):
    first = store.transactions_feed(0, 1)
    second = store.transactions_feed(first["next"], 1)
    assert [r["id"] for r in first["rows"] + second["rows"]] == [100, 101]
    assert second["more"] is False


def test_unit_values_of_another_users_position_are_not_served_nor_pulled(store):
    assert store.unitvalues(2151) == {"id_investment": 2151, "backfilled": False, "unitvalues": []}
    assert store.pending_unitvalues() == [900]


def test_pockets_only_of_the_current_user(db_path):
    plain = Store(db_path)
    seen = plain.pockets()
    assert Store(db_path, current_user=lambda: CURRENT).pockets() == [p for p in seen if p["id_account"] in (11, 12)]


def test_nothing_is_deleted(db_path, store):
    store.accounts()
    store.summary()
    assert {a["id"] for a in Store(db_path).accounts()} == {11, 12, 21, 22}


def test_no_current_user_serves_everything(db_path):
    for none in (Store(db_path), Store(db_path, current_user=lambda: None)):
        assert len(none.accounts()) == 4
        assert none.summary()["accounts"] == 4


def test_the_user_is_read_at_each_call(db_path):
    who = [CURRENT]
    s = Store(db_path, current_user=lambda: who[0])
    assert {a["id"] for a in s.accounts()} == {11, 12}
    who[0] = OLD
    assert {a["id"] for a in s.accounts()} == {21, 22}


def test_a_connection_without_user_stays_visible(db_path):
    """Stored by a build that did not keep the user: not provably another user's, served as before."""
    Store(db_path).ingest("CONNECTION_SYNCED", user_payload(CURRENT, 9, 31, 44) | {"user": None}, 30)
    assert {a["id"] for a in Store(db_path, current_user=lambda: CURRENT).accounts()} == {11, 12, 31, 32}


# --- ingest


def test_ingest_ignores_another_users_connection(store):
    assert store.ingest("CONNECTION_SYNCED", user_payload(OLD, 5, 41, 50), 30) is False
    assert {a["id"] for a in Store(store.path).accounts()} == {11, 12, 21, 22}


def test_ingest_ignores_events_of_another_users_rows(store):
    # ACCOUNT_SYNCED carries no user: the owner is the stored connection of `id_connection`
    other = {"id_webhook_data": 51, "id": 21, "id_connection": 2, "balance": 1.0, "currency": {"id": "EUR"}}
    assert store.ingest("ACCOUNT_SYNCED", other, 30) is False
    assert store.ingest("ACCOUNT_DISABLED", {"id_webhook_data": 52, "id": 21}, 30) is False
    assert store.ingest("CONNECTION_DELETED", {"id_webhook_data": 53, "connection": {"id": 2}}, 30) is False
    plain = Store(store.path)
    assert {a["id"] for a in plain.accounts()} == {11, 12, 21, 22}
    assert all(not a["disabled"] for a in plain.accounts())
    assert plain.connections()[0]["id"] in (2, 3) and len(plain.connections()) == 2


def test_ingest_still_stores_the_current_user(store):
    assert store.ingest("CONNECTION_SYNCED", user_payload(CURRENT, 8, 61, 54), 30) is True
    assert 61 in {a["id"] for a in store.accounts()}


def test_ingest_without_current_user_stores_everything(db_path):
    s = Store(db_path)
    assert s.ingest("CONNECTION_SYNCED", user_payload(99, 5, 41, 50), 30) is True


# --- HTTP


def post(client, event, payload):
    path = f"/webhook/{event}"
    body = json.dumps(payload).encode()
    return client.post(path, content=body, headers=signed(path, body))


def offline_powens(request):
    """A Powens that answers every list empty: no test reaches the real API (the token here is a fake)."""
    assert request.headers["authorization"] == "Bearer usertoken"
    return httpx.Response(200, json={"connections": [], "investments": [], "investmentvalues": []})


@pytest.fixture
def app_client(db_path, tmp_path):
    s = settings(tmp_path)
    s.user_file.write_text(json.dumps({"id_user": CURRENT, "auth_token": "usertoken"}))
    assert s.db_path == tmp_path / "powens.sqlite3"
    s.db_path.write_bytes(db_path.read_bytes())
    return TestClient(create_app(s, PowensClient(s, transport=httpx.MockTransport(offline_powens)))), s


def test_api_serves_only_the_configured_user(app_client):
    c, _ = app_client
    summary = c.get("/api/summary", headers=MTLS).json()
    assert summary["accounts"] == 2 and [x["id"] for x in summary["connections"]] == [3]
    assert {a["id"] for a in c.get("/api/accounts", headers=MTLS).json()["accounts"]} == {11, 12}


def test_webhook_of_another_user_is_acknowledged_not_stored_and_logged_without_body(app_client, caplog):
    c, s = app_client
    payload = user_payload(OLD, 5, 41, 55)
    payload["connection"]["accounts"][0]["name"] = "SECRET-WORDING-MARKER"
    with caplog.at_level("INFO", logger="powens_webhook"):
        r = post(c, "CONNECTION_SYNCED", payload)
    assert r.status_code == 200
    assert {a["id"] for a in Store(s.db_path).accounts()} == {11, 12, 21, 22}  # 41, 42 not stored
    log = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "not the configured Powens user" in log and "SECRET-WORDING-MARKER" not in log and "1000" not in log


def test_webhook_of_the_configured_user_is_still_stored(app_client):
    c, s = app_client
    assert post(c, "CONNECTION_SYNCED", user_payload(CURRENT, 8, 61, 56)).status_code == 200
    assert 61 in {a["id"] for a in c.get("/api/accounts", headers=MTLS).json()["accounts"]}


def test_without_user_file_everything_is_served(tmp_path, db_path):
    s = settings(tmp_path)
    s.db_path.write_bytes(db_path.read_bytes())
    c = TestClient(create_app(s))
    assert c.get("/api/summary", headers=MTLS).json()["accounts"] == 4
    assert post(c, "CONNECTION_SYNCED", user_payload(99, 5, 41, 57)).status_code == 200
    assert c.get("/api/summary", headers=MTLS).json()["accounts"] == 6


# --- review round 1 (#58)


def account_event(aid, conn, user, wid, **over):
    """An `ACCOUNT_SYNCED` body: a top-level `id_user` (checked on the host), `id_connection`."""
    return {
        "id_webhook_data": wid,
        "id": aid,
        "id_connection": conn,
        "id_user": user,
        "balance": 5.0,
        "currency": {"id": "EUR"},
        "name": "A",
        "type": "checking",
    } | over


@pytest.fixture
def fresh(tmp_path):
    """Current user 7; nothing stored: the old user's connection is gone from the store (host clean-up)."""
    return Store(tmp_path / "fresh.db", current_user=lambda: CURRENT)


def test_account_of_another_user_refused_even_with_no_stored_connection(fresh):
    assert fresh.ingest("ACCOUNT_SYNCED", account_event(21, 2, OLD, 1), 30) is False
    assert fresh.accounts() == []


def test_account_before_connection_of_another_user(fresh):
    assert fresh.ingest("ACCOUNT_SYNCED", account_event(21, 2, OLD, 1), 30) is False
    assert fresh.ingest("CONNECTION_SYNCED", user_payload(OLD, 2, 21, 2), 30) is False
    assert Store(fresh.path).accounts() == []


def test_connection_before_account_of_another_user(fresh):
    assert fresh.ingest("CONNECTION_SYNCED", user_payload(OLD, 2, 21, 1), 30) is False
    # no id_user on this one: the owner is known from the refused connection (ids only)
    ev = account_event(23, 2, OLD, 2)
    del ev["id_user"]
    assert fresh.ingest("ACCOUNT_SYNCED", ev, 30) is False
    assert Store(fresh.path).accounts() == []


def test_hidden_ownership_catches_rows_stored_later_by_an_unfiltered_build(fresh):
    fresh.ingest("CONNECTION_SYNCED", user_payload(OLD, 2, 21, 1), 30)
    Store(fresh.path).ingest("CONNECTION_SYNCED", user_payload(OLD, 2, 21, 2), 30)  # no filter: stored
    assert fresh.accounts() == []
    assert fresh.summary()["accounts"] == 0


def test_connection_deleted_of_another_user_refused_without_stored_connection(fresh):
    assert (
        fresh.ingest("CONNECTION_DELETED", {"id_webhook_data": 1, "id_user": OLD, "connection": {"id": 2}}, 30) is False
    )


def test_current_users_account_before_its_connection_is_stored(fresh):
    assert fresh.ingest("ACCOUNT_SYNCED", account_event(61, 8, CURRENT, 1), 30) is True
    assert fresh.ingest("CONNECTION_SYNCED", user_payload(CURRENT, 8, 61, 2), 30) is True
    assert {a["id"] for a in fresh.accounts()} == {61, 62}


def test_user_data_and_history_hide_the_other_users_accounts(db_path, store):
    plain = Store(db_path)
    plain.apply_edits([edit("e1", item=21, value=assign("me")), edit("e2", item=11, value=assign("me"))])
    assert [r["item"] for r in store.user_data(0, 100)["rows"]] == [11]
    assert [r["item"] for r in store.user_data_history(0, 100)["rows"]] == [11]


def test_edit_on_a_hidden_account_is_refused(store):
    got = store.apply_edits([edit("e3", item=21, value=assign("me"))])
    assert got[0]["status"] == "rejected" and got[0]["reason"] == "unknown item"
    assert Store(store.path, current_user=lambda: OLD).user_data(0, 100)["rows"] == []


def test_rules_do_not_count_hidden_accounts(store):
    # connector of the other user's connection is "Banque Test" too: a rule must see only account 11 and 12
    rule = edit("e4", field="data", item="r1", kind="rule", value=assign("me") | {"match": {"name": "courant"}})
    got = store.apply_edits([rule])
    assert got[0]["status"] == "applied"
    owners = {r["item"] for r in store.user_data(0, 100)["rows"] if r["kind"] == "account"}
    assert owners == {11}


def test_status_counts_what_is_set_aside(db_path, store):
    assert store.set_aside() == {"connections": 1, "accounts": 2, "transactions": 2}
    assert Store(db_path).set_aside() == {"connections": 0, "accounts": 0, "transactions": 0}


def test_refusal_logs_counts_and_ids_never_a_body(app_client, caplog):
    c, s = app_client
    ev = account_event(21, 2, OLD, 70, name="SECRET-WORDING-MARKER")
    with caplog.at_level("INFO", logger="powens_webhook"):
        assert post(c, "ACCOUNT_SYNCED", ev).status_code == 200
    log = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "id_user=3" in log and "set aside" in log and "accounts=2" in log
    assert "SECRET-WORDING-MARKER" not in log


def test_oldest_transaction_date_ignores_the_other_user(db_path):
    old = user_payload(OLD, 5, 41, 90)
    old["connection"]["accounts"][0]["transactions"][0]["date"] = "2020-01-01"
    Store(db_path).ingest("CONNECTION_SYNCED", old, 30)
    assert Store(db_path).summary()["oldest_transaction_date"] == "2020-01-01"
    assert Store(db_path, current_user=lambda: CURRENT).summary()["oldest_transaction_date"] == "2026-12-01"
