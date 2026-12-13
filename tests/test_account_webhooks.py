"""ACCOUNTS_FETCHED, ACCOUNT_FOUND and ACCOUNT_ENABLED update the state (#60).

Every payload is built from the properties Powens documents, nothing more
(docs.powens.com/api-reference/products/data-aggregation/bank-accounts.md, file read 2026-12-13, "Webhooks"):
- ACCOUNTS_FETCHED, lines 118-124: `user`, `connection` with `connector`, `sources` and `accounts` (BankAccount
  objects);
- ACCOUNT_ENABLED, lines 161-165: a BankAccount object whose `disabled` is null;
- ACCOUNT_FOUND, lines 167-173: `id`, `id_user`, `id_connection`, `disabled` (the discovery date) and `type`.
BankAccount properties: same file, "BankAccount object". `id_webhook_data` and `id_user` 7 are the repository's own
convention (see test_app.SYNCED).
"""

import json
import logging
import sqlite3

import pytest
from test_app import MTLS, SYNCED, signed
from test_syncing import Powens, by_id, listed

from powens_webhook.store import Store

DISCOVERED = "2026-12-13 09:00:00"

FETCHED = {
    "id_webhook_data": 60,
    "user": {"id": 7},
    "connection": {
        "id": 5,
        "id_user": 7,
        "state": None,
        "last_update": None,
        "connector": {"id": 40, "name": "Banque Neuve"},
        "sources": [{"id": 1, "name": "accounts", "disabled": None}],
        "accounts": [
            {
                "id": 51,
                "id_connection": 5,
                "id_user": 7,
                "original_name": "Compte courant",
                "name": "Compte courant",
                "type": "checking",
                "balance": 800.5,
                "currency": {"id": "EUR"},
                "disabled": None,
            },
            {
                "id": 52,
                "id_connection": 5,
                "id_user": 7,
                "original_name": "Livret A",
                "name": "Livret A",
                "type": "savings",
                "balance": 2000,
                "currency": {"id": "EUR"},
                "disabled": None,
            },
        ],
    },
}

FOUND = {
    "id_webhook_data": 61,
    "id": 53,
    "id_user": 7,
    "id_connection": 5,
    "disabled": DISCOVERED,
    "type": "checking",
}

ENABLED = {
    "id_webhook_data": 62,
    "id": 53,
    "id_connection": 5,
    "id_user": 7,
    "original_name": "Compte joint",
    "name": "Compte joint",
    "type": "checking",
    "balance": 300,
    "currency": {"id": "EUR"},
    "disabled": None,
}


def post(app, event, payload):
    path = f"/webhook/{event}"
    body = json.dumps(payload).encode()
    return app.post(path, content=body, headers=signed(path, body))


@pytest.fixture
def powens(tmp_path):
    return Powens(tmp_path, [listed(5)])


def accounts(p):
    return {a["id"]: a for a in p.app.get("/api/accounts", headers=MTLS).json()["accounts"]}


# --- criterion 2: ACCOUNTS_FETCHED makes the connection and its accounts known


def test_fetched_lists_the_accounts_with_their_connection(powens):
    assert post(powens.app, "ACCOUNTS_FETCHED", FETCHED).status_code == 200
    got = accounts(powens)
    assert set(got) == {51, 52}
    assert got[51]["id_connection"] == 5 and got[51]["name"] == "Compte courant" and got[51]["balance"] == 800.5
    assert got[51]["connector"] == "Banque Neuve" and got[51]["disabled"] is False


def test_fetched_lists_the_connection_in_the_summary(powens):
    post(powens.app, "ACCOUNTS_FETCHED", FETCHED)
    s = powens.summary()
    assert [c["id"] for c in s["connections"]] == [5]  # once: the stored entry takes over from case (a)
    assert s["connections"][0]["connector"] == "Banque Neuve"
    assert s["accounts"] == 2 and s["net_worth"] == {"EUR": 2800.5}


def test_fetched_connection_stays_syncing_until_its_first_connection_synced(powens):
    post(powens.app, "ACCOUNTS_FETCHED", FETCHED)
    assert by_id(powens.summary())[5]["syncing"] is True  # transactions are not processed yet
    post(powens.app, "CONNECTION_SYNCED", FETCHED | {"id_webhook_data": 70})
    assert by_id(powens.summary())[5]["syncing"] is False


def test_fetched_after_an_accepted_sync_does_not_start_a_syncing(powens):
    post(powens.app, "CONNECTION_SYNCED", SYNCED)  # connection 3, synced
    late = FETCHED | {"connection": FETCHED["connection"] | {"id": 3}, "id_webhook_data": 71}
    post(powens.app, "ACCOUNTS_FETCHED", late)
    assert by_id(powens.summary())[3]["syncing"] is False


def test_fetched_of_a_failed_connection_is_not_a_first_sync_running(tmp_path):
    p = Powens(tmp_path, [])
    failed = FETCHED | {"connection": FETCHED["connection"] | {"state": "wrongpass"}}
    post(p.app, "ACCOUNTS_FETCHED", failed)
    assert by_id(p.summary())[5]["syncing"] is False and by_id(p.summary())[5]["state"] == "wrongpass"


def test_fetched_keeps_what_the_sync_stored(powens):
    post(powens.app, "CONNECTION_SYNCED", SYNCED)
    tx = powens.app.get("/api/transactions", headers=MTLS).json()["transactions"]
    post(powens.app, "ACCOUNTS_FETCHED", FETCHED | {"id_webhook_data": 72})
    assert powens.app.get("/api/transactions", headers=MTLS).json()["transactions"] == tx
    assert {11, 12} <= set(accounts(powens))


# --- criterion 3: ACCOUNT_FOUND


def test_found_lists_the_new_account_disabled(powens):
    assert post(powens.app, "ACCOUNT_FOUND", FOUND).status_code == 200
    a = accounts(powens)[53]
    assert a["id_connection"] == 5 and a["type"] == "checking" and a["disabled"] is True
    assert a["name"] is None and a["balance"] is None
    assert powens.summary()["accounts"] == 0  # disabled: outside the totals


def test_found_leaves_a_stored_account_as_it_is(powens):
    post(powens.app, "CONNECTION_SYNCED", SYNCED)
    before = accounts(powens)[11]
    post(powens.app, "ACCOUNT_FOUND", FOUND | {"id": 11, "id_connection": 3, "disabled": DISCOVERED})
    assert accounts(powens)[11] == before and before["disabled"] is False


# --- criterion 4: ACCOUNT_ENABLED


def test_enabled_brings_a_disabled_account_back_into_the_net_worth(powens):
    post(powens.app, "ACCOUNTS_FETCHED", FETCHED)
    post(powens.app, "ACCOUNT_DISABLED", {"id_webhook_data": 63, "id": 51})
    assert powens.summary()["net_worth"] == {"EUR": 2000}
    assert post(powens.app, "ACCOUNT_ENABLED", ENABLED | {"id": 51, "id_webhook_data": 64}).status_code == 200
    assert accounts(powens)[51]["disabled"] is False
    # the payload's balance (300) replaces the stored one (800.5)
    assert powens.summary()["net_worth"] == {"EUR": 2300} and powens.summary()["accounts"] == 2


def test_enabled_after_found_enables_the_account(powens):
    post(powens.app, "ACCOUNT_FOUND", FOUND)
    post(powens.app, "ACCOUNT_ENABLED", ENABLED)
    assert accounts(powens)[53]["disabled"] is False


def test_enabled_after_found_fills_the_account_and_counts_it_in_the_net_worth(powens):
    post(powens.app, "ACCOUNTS_FETCHED", FETCHED)  # 2800.5 EUR
    post(
        powens.app, "ACCOUNT_FOUND", FOUND
    )  # a stub: no sync fills it before the enable (Powens syncs enabled accounts)
    assert powens.summary()["net_worth"] == {"EUR": 2800.5}
    post(powens.app, "ACCOUNT_ENABLED", ENABLED | {"last_update": "2026-12-13 10:00:00"})
    a = accounts(powens)[53]
    assert (a["name"], a["balance"], a["currency"], a["type"]) == ("Compte joint", 300, "EUR", "checking")
    assert a["id_connection"] == 5 and a["last_update"] == "2026-12-13 10:00:00" and a["disabled"] is False
    s = powens.summary()
    assert s["net_worth"] == {"EUR": 3100.5} and s["accounts"] == 3  # no "?" currency


def test_enabled_without_id_connection_keeps_the_stored_one(powens):
    post(powens.app, "ACCOUNT_FOUND", FOUND)
    post(powens.app, "ACCOUNT_ENABLED", {k: v for k, v in ENABLED.items() if k != "id_connection"})
    assert accounts(powens)[53]["id_connection"] == 5 and accounts(powens)[53]["balance"] == 300


def test_enabled_records_the_change_in_the_balance_history(tmp_path):
    store = Store(tmp_path / "s.db")
    store.ingest("ACCOUNTS_FETCHED", FETCHED, 30)
    store.ingest("ACCOUNT_DISABLED", {"id_webhook_data": 63, "id": 51}, 30)
    store.ingest("ACCOUNT_ENABLED", ENABLED | {"id": 51, "id_webhook_data": 64}, 30)
    rows = store.balance_history(0, 100)["rows"]
    assert [r["disabled"] for r in rows if r["id_account"] == 51] == [False, True, False]


def test_enabled_keeps_a_deleted_account_out_of_the_totals(powens):
    post(powens.app, "ACCOUNTS_FETCHED", FETCHED)
    post(powens.app, "ACCOUNT_DISABLED", {"id_webhook_data": 63, "id": 51})
    post(powens.app, "ACCOUNT_ENABLED", ENABLED | {"id": 51, "id_webhook_data": 64, "deleted": "2026-12-12 08:00:00"})
    assert accounts(powens)[51]["disabled"] is True


def test_enabled_for_an_unknown_account_is_kept_raw_logged_and_changes_nothing(powens, caplog):
    with caplog.at_level(logging.INFO, logger="powens_webhook"):
        assert post(powens.app, "ACCOUNT_ENABLED", ENABLED).status_code == 200
    assert accounts(powens) == {}
    with sqlite3.connect(powens.settings.db_path) as db:
        assert db.execute("SELECT event FROM events").fetchall() == [("ACCOUNT_ENABLED",)]
    assert any("ACCOUNT_ENABLED" in r.getMessage() and "53" in r.getMessage() for r in caplog.records)
    assert "Compte joint" not in caplog.text


def test_enabled_with_a_disabled_date_changes_nothing(powens):
    post(powens.app, "ACCOUNTS_FETCHED", FETCHED)
    post(powens.app, "ACCOUNT_ENABLED", ENABLED | {"id": 51, "disabled": DISCOVERED, "id_webhook_data": 65})
    assert accounts(powens)[51]["disabled"] is False  # untouched: Powens documents `disabled` null for this event
    post(powens.app, "ACCOUNT_DISABLED", {"id_webhook_data": 63, "id": 51})
    post(powens.app, "ACCOUNT_ENABLED", ENABLED | {"id": 51, "disabled": DISCOVERED, "id_webhook_data": 66})
    assert accounts(powens)[51]["disabled"] is True


# --- criterion 5: twice is once


@pytest.mark.parametrize(
    ("event", "payload", "ids"),
    [("ACCOUNTS_FETCHED", FETCHED, {51, 52}), ("ACCOUNT_FOUND", FOUND, {53}), ("ACCOUNT_ENABLED", ENABLED, {53})],
)
def test_each_payload_twice_is_one_row_per_account(powens, event, payload, ids):
    if event == "ACCOUNT_ENABLED":
        post(powens.app, "ACCOUNT_FOUND", FOUND)  # ENABLED only acts on an account the store holds
    for n in (1, 2, 3):
        # the same delivery (n=2) and a new delivery of the same data (n=3)
        post(powens.app, event, payload | {"id_webhook_data": payload["id_webhook_data"] + (100 if n == 3 else 0)})
        listed_ids = [a["id"] for a in powens.app.get("/api/accounts", headers=MTLS).json()["accounts"]]
        assert sorted(listed_ids) == sorted(ids)


# --- error behaviours


def test_a_bad_signature_is_refused_and_stores_nothing(powens):
    body = json.dumps(FETCHED).encode()
    headers = signed("/webhook/ACCOUNTS_FETCHED", body, secret="wrong")
    assert powens.app.post("/webhook/ACCOUNTS_FETCHED", content=body, headers=headers).status_code == 401
    assert accounts(powens) == {}


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("ACCOUNTS_FETCHED", {"id_webhook_data": 80, "user": {"id": 7}, "connection": {"accounts": []}}),
        ("ACCOUNTS_FETCHED", {"id_webhook_data": 81, "user": {"id": 7}, "connection": {"id": "5", "accounts": []}}),
        ("ACCOUNTS_FETCHED", {"id_webhook_data": 82, "user": {"id": 7}}),
        ("ACCOUNTS_FETCHED", {"id_webhook_data": 83, "user": {"id": 7}, "connection": [1]}),
        ("ACCOUNT_FOUND", {"id_webhook_data": 84, "id_user": 7, "id_connection": 5, "type": "checking"}),
        ("ACCOUNT_FOUND", {"id_webhook_data": 85, "id": "53", "id_user": 7, "id_connection": 5}),
        ("ACCOUNT_FOUND", {"id_webhook_data": 86, "id": True, "id_user": 7, "id_connection": 5}),
        ("ACCOUNT_ENABLED", {"id_webhook_data": 87, "id_user": 7, "disabled": None}),
        ("ACCOUNT_ENABLED", {"id_webhook_data": 88, "id": "51", "id_user": 7, "disabled": None}),
    ],
)
def test_a_payload_without_an_integer_id_is_skipped(powens, event, payload):
    assert post(powens.app, event, payload).status_code == 200
    assert accounts(powens) == {} and powens.summary()["connections"][0]["syncing"] is True  # still only case (a)


def test_an_account_without_an_integer_id_in_fetched_is_skipped_the_others_are_kept(powens):
    broken = FETCHED["connection"]["accounts"] + [{"id": "x", "type": "checking"}, "junk"]
    post(powens.app, "ACCOUNTS_FETCHED", FETCHED | {"connection": FETCHED["connection"] | {"accounts": broken}})
    assert set(accounts(powens)) == {51, 52}


def test_found_with_a_connection_the_store_never_saw_is_still_listed(powens):
    post(powens.app, "ACCOUNT_FOUND", FOUND | {"id_connection": 99})
    assert accounts(powens)[53]["id_connection"] == 99 and accounts(powens)[53]["connector"] is None


def test_another_users_events_are_set_aside(powens):
    post(powens.app, "ACCOUNTS_FETCHED", FETCHED | {"user": {"id": 8}, "id_webhook_data": 91})
    post(powens.app, "ACCOUNT_FOUND", FOUND | {"id_user": 8, "id": 77, "id_webhook_data": 92})
    assert accounts(powens) == {}
