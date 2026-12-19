"""#71: the credit type set by the user (`account.loan_type`): kept like the other edits, never computed on."""

import copy

import pytest
from test_app import SYNCED
from test_edits import MADE, current, edit, feed
from test_rules import rule

from powens_webhook.store import Store

CREDITS = [
    {"id": 14, "name": "Pret", "type": "loan", "balance": -150000, "currency": {"id": "EUR"}},
    {"id": 15, "name": "Conso", "type": "consumercredit", "balance": -5000, "currency": {"id": "EUR"}},
    {"id": 16, "name": "Revolving", "type": "revolvingcredit", "balance": -300, "currency": {"id": "EUR"}},
]


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "state.db")
    payload = copy.deepcopy(SYNCED)
    payload["connection"]["accounts"] += copy.deepcopy(CREDITS)
    s.ingest("CONNECTION_SYNCED", payload, 30)
    return s


def loan_type(eid, value="mortgage", item=14, op="set"):
    return edit(eid, field="loan_type", value=value, item=item, op=op)


@pytest.mark.parametrize("value", ["mortgage", "consumercredit", "revolvingcredit", "other"])
@pytest.mark.parametrize("item", [14, 15, 16])
def test_every_credit_takes_every_type(store, item, value):
    res = store.apply_edits([loan_type("e1", value, item)])
    assert res == [{"id": "e1", "status": "applied"}]
    assert current(store) == {("account", item, "loan_type"): (value, "iphone")}


@pytest.mark.parametrize("value", ["loan", "Mortgage", "", None, 1, ["mortgage"], {"type": "mortgage"}])
def test_a_value_off_the_list_is_refused(store, value):
    res = store.apply_edits([loan_type("e1", value)])
    assert res == [{"id": "e1", "status": "rejected", "reason": "bad value"}]
    assert feed(store) == []


def test_an_account_that_is_not_a_credit_is_refused(store):
    res = store.apply_edits([loan_type("e1", item=11)])
    assert res == [{"id": "e1", "status": "rejected", "reason": "not a credit"}]
    assert feed(store) == []


def test_an_unknown_account_is_refused(store):
    res = store.apply_edits([loan_type("e1", item=999)])
    assert res == [{"id": "e1", "status": "rejected", "reason": "unknown item"}]


def test_clear_gives_the_bank_type_back(store):
    """`null` comes back: the phone uses Powens' `loan.type` again."""
    store.apply_edits([loan_type("e1"), loan_type("e2", op="clear")])
    assert current(store) == {("account", 14, "loan_type"): (None, None)}


def test_every_change_is_in_the_history(store):
    store.apply_edits([loan_type("e1", "other"), loan_type("e2", "mortgage"), loan_type("e3", op="clear")])
    rows = [r for r in store.user_data_history(0, 1000)["rows"] if r["field"] == "loan_type"]
    assert [r["value"] for r in rows] == ["other", "mortgage", None]
    assert all(r["made_at"] == MADE and r["actor"] == "iphone" for r in rows)


def test_clear_is_accepted_off_a_credit(store):
    """Nothing to unpin is still `applied`, as for the other fields."""
    assert store.apply_edits([loan_type("e1", item=11, op="clear")]) == [{"id": "e1", "status": "applied"}]


def test_a_credit_retyped_by_powens_can_still_be_cleared(store):
    store.apply_edits([loan_type("e1")])
    payload = copy.deepcopy(SYNCED)
    payload["id_webhook_data"] = 43
    payload["connection"]["accounts"] += [dict(copy.deepcopy(CREDITS[0]), type="checking")]
    store.ingest("CONNECTION_SYNCED", payload, 31)
    assert store.apply_edits([loan_type("e2", "other")]) == [
        {"id": "e2", "status": "rejected", "reason": "not a credit"}
    ]
    assert current(store)[("account", 14, "loan_type")] == ("mortgage", "iphone"), "the set type is kept"
    assert store.apply_edits([loan_type("e3", op="clear")]) == [{"id": "e3", "status": "applied"}]
    assert current(store)[("account", 14, "loan_type")] == (None, None)


def test_clearing_the_type_leaves_the_assignments_alone(store):
    """A pinned assignment stays pinned, a rule-made one is not written again."""
    store.apply_edits([edit("a1", item=14, value="partner"), rule("r1", "r1", match={"name": "conso"}, owner="joint")])
    before = [r for r in store.user_data_history(0, 1000)["rows"] if r["field"] == "assignment"]
    store.apply_edits([loan_type("e1", item=14), loan_type("e2", item=14, op="clear")])
    store.apply_edits([loan_type("e3", item=15), loan_type("e4", item=15, op="clear")])
    after = [r for r in store.user_data_history(0, 1000)["rows"] if r["field"] == "assignment"]
    assert after == before
    assert current(store)[("account", 14, "assignment")] == ({"owner": "partner", "share": 0}, "iphone")
    assert current(store)[("account", 15, "assignment")][1] == "rule"


def test_replay_is_a_duplicate(store):
    store.apply_edits([loan_type("e1")])
    assert store.apply_edits([loan_type("e1")]) == [{"id": "e1", "status": "duplicate"}]


def test_the_owner_assignment_is_untouched(store):
    store.apply_edits([edit("a1", item=14), loan_type("e1")])
    assert current(store) == {
        ("account", 14, "assignment"): ({"owner": "me", "share": 100}, "iphone"),
        ("account", 14, "loan_type"): ("mortgage", "iphone"),
    }
