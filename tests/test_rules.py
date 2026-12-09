"""#4: owner assignment rules on the host (connector, IBAN, account name -> owner and share).

A rule arrives through the write API (`rule.data`); an incoherent one is refused with its reason
(`backend.rules`, app repository docs/DECISIONS.md). Rules never overwrite a value pinned from the iPhone.
"""

import copy
import sqlite3

import pytest
from starlette.testclient import TestClient
from test_app import MTLS, SYNCED, post_synced, settings
from test_edits import MADE, assign, current, edit

from powens_webhook.server import create_app
from powens_webhook.store import Store

IBAN = "FR7630001007941234567890185"


def synced(wid, accounts=None, connection=3, connector="Banque Test"):
    p = copy.deepcopy(SYNCED)
    p["id_webhook_data"] = wid
    p["connection"]["id"] = connection
    p["connection"]["connector"] = {"name": connector}
    if accounts is not None:
        p["connection"]["accounts"] = accounts
    return p


def account(aid, name, iban=None):
    return {"id": aid, "name": name, "type": "checking", "balance": 1, "currency": {"id": "EUR"}, "iban": iban}


def rule(eid, item, match=None, owner="me", share=None, op="set"):
    value = assign(owner, share) | {"match": {"name": "courant"} if match is None else match}
    return edit(eid, field="data", value=value, item=item, op=op, kind="rule")


def assignments(store):
    return {k[1]: v for k, v in current(store).items() if k[0] == "account"}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "state.db")
    s.ingest("CONNECTION_SYNCED", SYNCED, 30)  # accounts 11 "Compte courant" and 12 "PEA", connector "Banque Test"
    return s


# --- an accepted rule assigns the accounts it matches


def test_rule_on_name_assigns_matching_accounts_only(store):
    assert store.apply_edits([rule("e1", "r1", {"name": "COURANT"}, "joint", 60)]) == [
        {"id": "e1", "status": "applied"}
    ]
    assert assignments(store) == {11: (assign("joint", 60), "rule")}
    assert current(store)[("rule", "r1", "data")] == (assign("joint", 60) | {"match": {"name": "COURANT"}}, "iphone")


def test_rule_on_connector_and_on_iban(store):
    store.ingest("CONNECTION_SYNCED", synced(43, [account(21, "Livret", "FR76 3000 1007 9412 3456 7890 185")], 4), 30)
    res = store.apply_edits(
        [rule("e1", "r1", {"iban": IBAN.lower()}, "partner"), rule("e2", "r2", {"connector": "Banque Test"}, "me")]
    )
    assert [r["status"] for r in res] == ["applied", "rejected"]  # r2 also matches 21: an overlap
    assert assignments(store) == {21: (assign("partner"), "rule")}


def test_all_criteria_of_a_rule_must_match(store):
    store.ingest("CONNECTION_SYNCED", synced(43, [account(21, "Compte courant")], 4, "Autre Banque"), 30)
    store.apply_edits([rule("e1", "r1", {"connector": "Autre Banque", "name": "courant"}, "partner")])
    assert assignments(store) == {21: (assign("partner"), "rule")}


def test_rule_change_is_traced_with_the_rule_as_actor(store):
    store.apply_edits([rule("e1", "r1")])
    log = [x for x in store.edit_log() if x["kind"] == "account"]
    assert [(x["item"], x["new_value"], x["source"], x["actor"]) for x in log] == [(11, assign("me"), "rule", "rule")]
    assert log[0]["made_at"]


# --- an incoherent rule is never accepted


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("me", "bad value"),
        ({"match": {"name": "x"}, "owner": "child", "share": 100}, "bad value"),
        ({"match": {"name": "x"}, "owner": "joint", "share": 101}, "bad value"),
        ({"match": {"name": "x"}, "owner": "joint", "share": True}, "bad value"),
        ({"match": {"name": 3}, "owner": "me", "share": 100}, "bad value"),
        ({"match": {"name": "x" * 101}, "owner": "me", "share": 100}, "bad value"),
        ({"match": {"iban": "not an iban"}, "owner": "me", "share": 100}, "bad value"),
        ({"match": {"connector": ""}, "owner": "me", "share": 100}, "bad value"),
        ({"match": ["name"], "owner": "me", "share": 100}, "bad value"),
        ({"match": {"name": "x"}, "owner": "me"}, "missing key"),
        ({"owner": "me", "share": 100}, "missing key"),
        ({"match": {"name": "x"}, "owner": "me", "share": 100, "priority": 1}, "unknown key"),
        ({"match": {"name": "x", "type": "pea"}, "owner": "me", "share": 100}, "unknown key"),
        ({"match": {"name": "x"}, "owner": "me", "share": 50}, "share does not match owner"),
        ({"match": {"name": "x"}, "owner": "partner", "share": 50}, "share does not match owner"),
        ({"match": {"name": "x"}, "owner": "joint", "share": 100}, "share does not match owner"),
        ({"match": {}, "owner": "me", "share": 100}, "rule matches every account"),
        ({"match": {"name": ""}, "owner": "me", "share": 100}, "rule matches every account"),
        ({"match": {"name": " \t"}, "owner": "me", "share": 100}, "rule matches every account"),
        ({"match": {"connector": "Banque Inconnue"}, "owner": "me", "share": 100}, "unknown connector"),
    ],
)
def test_incoherent_rule_is_rejected_and_nothing_written(store, value, reason):
    res = store.apply_edits([edit("e1", field="data", value=value, item="r1", kind="rule")])
    assert res == [{"id": "e1", "status": "rejected", "reason": reason}]
    assert current(store) == {} and store.edit_log() == []


@pytest.mark.parametrize("item", [11, "", "a b", "x" * 65, None])
def test_rule_id_must_be_a_client_id(store, item):
    assert store.apply_edits([rule("e1", item)])[0] == {"id": "e1", "status": "rejected", "reason": "unknown item"}


def test_same_criteria_with_another_outcome_conflicts(store):
    store.apply_edits([rule("e1", "r1", {"name": "Zzz", "iban": IBAN}, "me")])
    res = store.apply_edits(
        [rule("e2", "r2", {"iban": "fr76 3000 1007 9412 3456 7890 185", "name": " zzz "}, "partner")]
    )
    assert res == [{"id": "e2", "status": "rejected", "reason": "conflicts with rule r1"}]
    assert ("rule", "r2", "data") not in current(store)


def test_same_criteria_with_the_same_outcome_is_accepted(store):
    res = store.apply_edits([rule("e1", "r1", {"name": "courant"}), rule("e2", "r2", {"name": "Courant"})])
    assert [r["status"] for r in res] == ["applied", "applied"]
    assert assignments(store) == {11: (assign("me"), "rule")}


def test_overlap_on_a_current_account_is_rejected(store):
    store.apply_edits([rule("e1", "r1", {"name": "courant"}, "me")])
    res = store.apply_edits([rule("e2", "r2", {"connector": "Banque Test"}, "joint", 50)])
    assert res == [{"id": "e2", "status": "rejected", "reason": "overlaps rule r1 on account 11"}]
    assert assignments(store) == {11: (assign("me"), "rule")}


def test_two_rules_on_one_account_with_the_same_outcome_do_not_overlap(store):
    res = store.apply_edits([rule("e1", "r1", {"name": "courant"}), rule("e2", "r2", {"connector": "Banque Test"})])
    assert [r["status"] for r in res] == ["applied", "applied"]
    assert assignments(store) == {11: (assign("me"), "rule"), 12: (assign("me"), "rule")}


def test_a_rule_is_not_in_conflict_with_itself_when_changed(store):
    store.apply_edits([rule("e1", "r1", {"name": "courant"}, "me")])
    assert store.apply_edits([rule("e2", "r1", {"name": "courant"}, "partner")]) == [{"id": "e2", "status": "applied"}]
    assert assignments(store) == {11: (assign("partner"), "rule")}


def test_rejected_rule_leaves_the_rest_of_the_batch_applied(store):
    res = store.apply_edits([rule("e1", "r1", {}), rule("e2", "r2", {"name": "pea"}, "partner")])
    assert [r["status"] for r in res] == ["rejected", "applied"]
    assert assignments(store) == {12: (assign("partner"), "rule")}


# --- accepted with a note


def test_rule_matching_no_account_is_kept_with_a_note(store):
    res = store.apply_edits([rule("e1", "r1", {"name": "livret"}, "partner")])
    assert res == [{"id": "e1", "status": "applied", "notes": ["matches 0 accounts"]}]
    assert assignments(store) == {}
    store.ingest("ACCOUNT_SYNCED", account(31, "Livret A") | {"id_webhook_data": 50, "id_connection": 3}, 30)
    assert assignments(store) == {31: (assign("partner"), "rule")}


def test_pinned_accounts_are_not_changed_and_the_result_says_so(store):
    store.apply_edits([edit("p1", value="partner", item=11)])
    res = store.apply_edits([rule("e1", "r1", {"connector": "Banque Test"}, "me")])
    assert res == [{"id": "e1", "status": "applied", "notes": ["1 account pinned, not changed"]}]
    assert assignments(store) == {11: (assign("partner"), "iphone"), 12: (assign("me"), "rule")}


# --- manual > rule, and back


def test_pin_wins_over_a_rule_and_clearing_the_pin_gives_the_rule_back(store):
    store.apply_edits([rule("e1", "r1"), edit("e2", value="partner", item=11)])
    assert assignments(store)[11] == (assign("partner"), "iphone")
    store.apply_edits([edit("e3", op="clear", item=11)])
    assert assignments(store)[11] == (assign("me"), "rule")


def test_clearing_a_rule_unassigns_what_it_assigned_but_not_a_pin(store):
    store.apply_edits([rule("e1", "r1", {"connector": "Banque Test"}), edit("e2", value="joint", item=12)])
    assert store.apply_edits([rule("e3", "r1", op="clear")]) == [{"id": "e3", "status": "applied"}]
    assert assignments(store) == {11: (None, None), 12: (assign("joint"), "iphone")}
    assert current(store)[("rule", "r1", "data")] == (None, None)


def test_changing_a_rule_reassigns(store):
    store.apply_edits([rule("e1", "r1", {"name": "courant"}), rule("e2", "r1", {"name": "pea"})])
    assert assignments(store) == {11: (None, None), 12: (assign("me"), "rule")}


# --- at ingestion


def test_sync_keeps_pins_and_rule_assignments_without_a_new_change(store):
    store.apply_edits([rule("e1", "r1"), edit("e2", value="partner", item=12)])
    before = (store.user_data(0, 1000), store.edit_log())
    store.ingest("CONNECTION_SYNCED", synced(43), 30)
    assert (store.user_data(0, 1000), store.edit_log()) == before


def test_renamed_account_follows_the_rules_unless_pinned(store):
    store.apply_edits([rule("e1", "r1", {"name": "courant"}), rule("e2", "r2", {"name": "joint"}, "joint", 50)])
    store.apply_edits([edit("e3", value="partner", item=12)])
    store.ingest("CONNECTION_SYNCED", synced(43, [account(11, "Compte joint"), account(12, "Compte courant")]), 30)
    assert assignments(store) == {11: (assign("joint", 50), "rule"), 12: (assign("partner"), "iphone")}


def test_account_matched_by_rules_with_different_outcomes_is_left_unassigned(store):
    # an overlap that appears later (a renamed account): never a guess
    store.apply_edits([rule("e1", "r1", {"name": "courant"}, "me"), rule("e2", "r2", {"name": "perso"}, "partner")])
    assert assignments(store) == {11: (assign("me"), "rule")}
    store.ingest("CONNECTION_SYNCED", synced(43, [account(11, "Compte courant perso")]), 30)
    assert assignments(store) == {11: (None, None)}
    store.ingest("ACCOUNT_SYNCED", account(41, "Courant perso bis") | {"id_webhook_data": 51, "id_connection": 3}, 30)
    assert 41 not in assignments(store)


def test_connector_renamed_without_its_accounts_in_the_payload_reassigns_them(store):
    store.apply_edits([rule("e1", "r1", {"connector": "Banque Test"}, "partner")])
    assert set(assignments(store)) == {11, 12}
    store.ingest("CONNECTION_SYNCED", synced(43, [], connector="Banque Test Pro"), 30)
    assert assignments(store) == {11: (None, None), 12: (None, None)}


def test_label_is_kept_by_account_id_when_the_account_comes_back(store):
    store.apply_edits([edit("e1", value="partner", item=11)])
    store.ingest("CONNECTION_DELETED", {"id_webhook_data": 60, "id": 3}, 30)
    store.ingest("CONNECTION_SYNCED", synced(61), 30)
    assert assignments(store) == {11: (assign("partner"), "iphone")}


def test_unknown_connector_becomes_known_once_synced(store):
    assert store.apply_edits([rule("e1", "r1", {"connector": "Autre Banque"})])[0]["reason"] == "unknown connector"
    store.ingest("CONNECTION_SYNCED", synced(43, [account(21, "Livret")], 4, "Autre Banque"), 30)
    assert store.apply_edits([rule("e2", "r1", {"connector": "Autre Banque"})]) == [{"id": "e2", "status": "applied"}]
    assert assignments(store) == {21: (assign("me"), "rule")}


# --- persistence and API


def test_a_database_with_stored_assignments_is_read_unchanged(tmp_path):
    s = Store(tmp_path / "state.db")
    s.ingest("CONNECTION_SYNCED", SYNCED, 30)
    s.apply_edits([edit("e1", value="partner", item=11)])
    before = (s.user_data(0, 1000), s.edit_log())
    with sqlite3.connect(tmp_path / "state.db") as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    again = Store(tmp_path / "state.db")
    again.ingest("CONNECTION_SYNCED", synced(43), 30)
    assert (again.user_data(0, 1000), again.edit_log()) == before
    with sqlite3.connect(tmp_path / "state.db") as db:
        assert {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")} == tables


def test_rules_through_the_api(tmp_path):
    client = TestClient(create_app(settings(tmp_path)))
    assert post_synced(client).status_code == 200
    body = {"edits": [rule("e1", "r1", {"name": "pea"}, "joint", 30), rule("e2", "r2", {"name": ""})]}
    assert client.post("/api/edits", json=body).status_code == 403
    res = client.post("/api/edits", json=body, headers=MTLS)
    assert res.status_code == 200
    assert res.json()["results"] == [
        {"id": "e1", "status": "applied"},
        {"id": "e2", "status": "rejected", "reason": "rule matches every account"},
    ]
    rows = client.get("/api/user-data", headers=MTLS).json()["rows"]
    assert {(r["kind"], r["item"], r["source"]) for r in rows} == {("rule", "r1", "iphone"), ("account", 12, "rule")}
    history = client.get("/api/user-data/history", headers=MTLS).json()["rows"]
    assert [(r["kind"], r["actor"]) for r in history] == [("rule", "iphone"), ("account", "rule")]
