"""#25: loan details on /api/accounts and employee-savings pockets on /api/pockets, from what the webhooks carry.

Sources (docs.powens.com, API reference):
- "Bank accounts" › BankAccount: `loan`, "Loan object or null. For loan accounts, the loan details"; › Loan object.
- "Bank accounts" › Accounts synced: `investments[].pockets`, "On each investment item, the new pockets that were
  found".
- "Pockets" › Pocket object (`deleted`: "Deletion date for pockets that no longer exist") and PocketCondition values.
"""

import copy
import json
import sqlite3

import pytest
from starlette.testclient import TestClient
from test_app import MTLS, SYNCED, post_synced, settings

from powens_webhook.extras import LOAN_FIELDS
from powens_webhook.server import create_app
from powens_webhook.store import Store

LOAN = {
    "total_amount": 200000,
    "maturity_date": "2040-01-05",
    "next_payment_amount": 950.25,
    "next_payment_date": "2027-01-05",
    "rate": 1.35,
    "nb_payments_left": 157,
    "nb_payments_done": 83,
    "nb_payments_total": 240,
    "insurance_amount": 30.5,
    "duration": 240,
    "type": "mortgage",
}


def pocket(pid=5000, **over):
    return {
        "id": pid,
        "id_investment": 910,
        "id_account": 13,
        "label": "Plan 2024",
        "quantity": 12.5,
        "value": 1500.75,
        "condition": "date",
        "availability_date": "2029-06-01",
        "deleted": None,
        "last_update": "2026-12-06 10:00:00",
    } | over


def savings(wid, pockets, **acc_over):
    """ACCOUNT_SYNCED of an employee-savings account 13 with one position 910."""
    inv = {"id": 910, "id_account": 13, "label": "Fonds Test", "code": "QS0000000001", "valuation": 1500.75}
    if pockets is not None:
        inv["pockets"] = pockets
    acc = {"id": 13, "id_connection": 3, "name": "PEE", "type": "pee", "balance": 1500.75, "currency": {"id": "EUR"}}
    return acc | {"id_webhook_data": wid, "investments": [inv]} | acc_over


def loan_account(wid=50, **over):
    acc = {"id": 14, "id_connection": 3, "name": "Pret", "type": "loan", "balance": -150000, "currency": {"id": "EUR"}}
    return acc | {"id_webhook_data": wid, "loan": LOAN} | over


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "state.db")


def account(store, acc_id):
    return next(a for a in store.accounts() if a["id"] == acc_id)


# --- loan


def test_loan_account_exposes_every_documented_field(store):
    store.ingest("ACCOUNT_SYNCED", loan_account(), 30)
    loan = account(store, 14)["loan"]
    assert set(loan) == set(LOAN_FIELDS)
    assert {k: loan[k] for k in LOAN} == LOAN
    assert loan["insurance_rate"] is None  # documented, not sent: null


def test_loan_fields_match_the_documented_loan_object():
    assert len(LOAN_FIELDS) == len(set(LOAN_FIELDS)) == 21
    assert {"rate", "maturity_date", "nb_payments_left", "next_payment_date", "insurance_label", "type"} <= set(
        LOAN_FIELDS
    )


def test_undocumented_loan_key_is_not_served(store):
    store.ingest("ACCOUNT_SYNCED", loan_account(loan=LOAN | {"internal_ref": "x"}), 30)
    assert "internal_ref" not in account(store, 14)["loan"]


@pytest.mark.parametrize("sent", [None, "mortgage", [], 3])
def test_no_loan_object_is_null(store, sent):
    store.ingest("ACCOUNT_SYNCED", loan_account(loan=sent), 30)
    assert account(store, 14)["loan"] is None


def test_account_without_loan_key_has_null_loan(store):
    store.ingest("CONNECTION_SYNCED", SYNCED, 30)
    assert all(a["loan"] is None for a in store.accounts())


def test_loan_is_served_by_the_api(tmp_path):
    client = TestClient(create_app(settings(tmp_path)))
    payload = copy.deepcopy(SYNCED)
    payload["connection"]["accounts"].append({k: v for k, v in loan_account().items() if k != "id_webhook_data"})
    assert post_synced(client, payload).status_code == 200
    got = client.get("/api/accounts", headers=MTLS).json()["accounts"]
    assert next(a for a in got if a["id"] == 14)["loan"]["rate"] == 1.35


# --- pockets


def test_pockets_of_a_synced_account_are_listed(store):
    store.ingest("ACCOUNT_SYNCED", savings(1, [pocket(), pocket(5001, condition="retirement", value=10)]), 30)
    assert store.pockets() == [
        {
            "id": 5000,
            "id_investment": 910,
            "id_account": 13,
            "label": "Plan 2024",
            "quantity": 12.5,
            "value": 1500.75,
            "condition": "date",
            "availability_date": "2029-06-01",
        },
        {
            "id": 5001,
            "id_investment": 910,
            "id_account": 13,
            "label": "Plan 2024",
            "quantity": 12.5,
            "value": 10,
            "condition": "retirement",
            "availability_date": "2029-06-01",
        },
    ]


def test_pockets_in_connection_synced_are_listed_too(store):
    payload = copy.deepcopy(SYNCED)
    payload["connection"]["accounts"][1]["investments"][0]["pockets"] = [pocket(id_investment=900, id_account=12)]
    store.ingest("CONNECTION_SYNCED", payload, 30)
    assert [(p["id"], p["id_investment"], p["id_account"]) for p in store.pockets()] == [(5000, 900, 12)]


def test_pocket_ids_default_to_the_enclosing_investment_and_account(store):
    bare = {k: v for k, v in pocket().items() if k not in ("id_investment", "id_account")}
    store.ingest("ACCOUNT_SYNCED", savings(1, [bare]), 30)
    assert [(p["id_investment"], p["id_account"]) for p in store.pockets()] == [(910, 13)]


def test_a_changed_pocket_replaces_its_row(store):
    store.ingest("ACCOUNT_SYNCED", savings(1, [pocket()]), 30)
    store.ingest("ACCOUNT_SYNCED", savings(2, [pocket(value=1600, condition="available")]), 30)
    assert [(p["id"], p["value"], p["condition"]) for p in store.pockets()] == [(5000, 1600, "available")]


def test_the_webhook_list_is_only_the_new_pockets_so_an_absent_one_stays(store):
    store.ingest("ACCOUNT_SYNCED", savings(1, [pocket(), pocket(5001)]), 30)
    store.ingest("ACCOUNT_SYNCED", savings(2, [pocket(5001, value=2)]), 30)
    store.ingest("ACCOUNT_SYNCED", savings(3, None), 30)
    assert [(p["id"], p["value"]) for p in store.pockets()] == [(5000, 1500.75), (5001, 2)]


def test_pockets_of_a_position_the_account_no_longer_holds_go(store):
    store.ingest("ACCOUNT_SYNCED", savings(1, [pocket(7, id_investment=100)]), 30)
    other = savings(2, None)
    other["investments"] = [{"id": 101, "id_account": 13, "label": "Autre", "valuation": 10}]
    # a webhook lists the new positions only (#18): the position it does not name is still held, its pocket too
    store.ingest("ACCOUNT_SYNCED", other, 30)
    assert [p["id"] for p in store.pockets()] == [7]
    # the list read from the Powens API is the whole portfolio: position 100 left, its pocket goes
    store.replace_investments(other["investments"], account=13)
    assert store.pockets() == []


def test_pockets_of_a_position_powens_dates_deleted_go(store):
    store.ingest("ACCOUNT_SYNCED", savings(1, [pocket(7, id_investment=100)]), 30)
    gone = {"id": 100, "id_account": 13, "label": "Fonds", "valuation": 10, "deleted": "2026-12-06 08:00:00"}
    store.replace_investments([gone], account=13)
    assert store.pockets() == []


def test_pockets_of_a_position_a_webhook_dates_deleted_go(store):
    # same rule as the API list (#45): the position is served deleted, so its pockets are not served
    store.ingest("ACCOUNT_SYNCED", savings(1, [pocket(7, id_investment=100)]), 30)
    gone = {"id": 100, "id_account": 13, "label": "Fonds", "valuation": 10, "deleted": "2026-12-06 08:00:00"}
    payload = savings(2, None)
    payload["investments"] = [gone]
    store.ingest("ACCOUNT_SYNCED", payload, 30)
    assert [i["deleted"] for i in store.investments() if i["id"] == 100] == [True]
    assert store.pockets() == []
    # a pocket the same webhook carries for that position is not kept either
    payload = savings(3, None)
    payload["investments"] = [gone | {"pockets": [pocket(8, id_investment=100)]}]
    store.ingest("ACCOUNT_SYNCED", payload, 30)
    assert store.pockets() == []


def test_a_pocket_powens_dates_deleted_leaves(store):
    store.ingest("ACCOUNT_SYNCED", savings(1, [pocket(), pocket(5001)]), 30)
    store.ingest("ACCOUNT_SYNCED", savings(2, [pocket(deleted="2026-12-07")]), 30)
    assert [p["id"] for p in store.pockets()] == [5001]


def test_a_pocket_first_seen_deleted_is_never_listed(store):
    store.ingest("ACCOUNT_SYNCED", savings(1, [pocket(deleted="2026-12-07")]), 30)
    assert store.pockets() == []


@pytest.mark.parametrize("bad", [{"label": "no id"}, "text", None, {"id": "5000"}, {"id": True}])
def test_a_malformed_pocket_is_skipped_and_the_others_kept(store, bad):
    assert store.ingest("ACCOUNT_SYNCED", savings(1, [bad, pocket()]), 30)
    assert [p["id"] for p in store.pockets()] == [5000]


@pytest.mark.parametrize("bad", ["text", {"a": 1}, 3])
def test_a_pockets_value_that_is_not_a_list_is_ignored(store, bad):
    assert store.ingest("ACCOUNT_SYNCED", savings(1, bad), 30)
    assert store.pockets() == []


def test_unknown_condition_is_served_as_sent(store):
    # Powens: "additional values may be added in the future", the app has the fallback
    store.ingest("ACCOUNT_SYNCED", savings(1, [pocket(condition="vesting")]), 30)
    assert store.pockets()[0]["condition"] == "vesting"


def test_pockets_of_an_account_out_of_the_totals_are_not_listed(store):
    store.ingest("ACCOUNT_SYNCED", savings(1, [pocket()]), 30)
    store.ingest("ACCOUNT_SYNCED", savings(2, None, deleted="2026-12-07 08:00:00"), 30)
    assert store.pockets() == []
    store.ingest("ACCOUNT_SYNCED", savings(3, None), 30)  # found again at the bank: its pockets are back
    assert [p["id"] for p in store.pockets()] == [5000]


def test_account_disabled_removes_its_pockets(store):
    store.ingest("ACCOUNT_SYNCED", savings(1, [pocket()]), 30)
    store.ingest("ACCOUNT_SYNCED", savings(2, [pocket(6000, id_account=15)], id=15), 30)
    store.ingest("ACCOUNT_DISABLED", {"id_webhook_data": 3, "id": 13}, 30)
    store.ingest("ACCOUNT_SYNCED", savings(4, None), 30)  # enabled again: nothing comes back by itself
    assert [p["id"] for p in store.pockets()] == [6000]


def test_connection_deleted_removes_its_pockets(store, tmp_path):
    store.ingest("ACCOUNT_SYNCED", savings(1, [pocket()]), 30)
    store.ingest("ACCOUNT_SYNCED", savings(2, [pocket(6000, id_account=15)], id=15, id_connection=4), 30)
    store.ingest("CONNECTION_DELETED", {"id_webhook_data": 3, "id": 3}, 30)
    with sqlite3.connect(tmp_path / "state.db") as db:
        assert db.execute("SELECT id FROM pockets").fetchall() == [(6000,)]


def test_pockets_stored_before_the_table_existed_are_recovered_once(tmp_path):
    path = tmp_path / "state.db"
    Store(path).ingest("ACCOUNT_SYNCED", savings(1, [pocket(), pocket(5001, deleted="2026-12-07")]), 30)
    with sqlite3.connect(path) as db:  # a database written by the version before this one
        assert json.loads(db.execute("SELECT raw FROM investments").fetchone()[0])["pockets"]
        db.execute("DROP TABLE pockets")
    assert [p["id"] for p in Store(path).pockets()] == [5000]
    # once: a later start does not bring back what a webhook removed since
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM pockets")
    assert Store(path).pockets() == []


def test_pockets_route_needs_the_client_certificate_and_serves_the_list(tmp_path):
    client = TestClient(create_app(settings(tmp_path)))
    payload = copy.deepcopy(SYNCED)
    payload["connection"]["accounts"][1]["investments"][0]["pockets"] = [pocket(id_investment=900, id_account=12)]
    assert post_synced(client, payload).status_code == 200
    assert client.get("/api/pockets").status_code == 403
    got = client.get("/api/pockets", headers=MTLS)
    assert got.status_code == 200
    assert [(p["id"], p["condition"]) for p in got.json()["pockets"]] == [(5000, "date")]
