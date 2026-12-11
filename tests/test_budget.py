"""#5 lot 1: categories, the manual category of a transaction and budgets, written through the write API (#11).

Decisions (app repository docs/DECISIONS.md): `category.model` (the user's own list, two levels, a deletion in use
is refused), `budget.model` (one standing monthly amount per category, a rollover flag), `budget.compute` (the phone
computes: nothing here is derived).
"""

import pytest
from starlette.testclient import TestClient
from test_app import MTLS, SYNCED, settings

from powens_webhook.server import create_app
from powens_webhook.store import Store

MADE = "2026-12-10T09:00:00+00:00"
FOOD = {"label": "Food", "kind": "spending"}
GROCERIES = {"label": "Groceries", "kind": "spending", "parent": "food"}
SALARY = {"label": "Salary", "kind": "income"}
BUDGET = {"amount": 400, "currency": "EUR", "rollover": False}
GONE = {"id": 100, "date": "2026-12-01", "value": -12.3, "wording": "BOULANGERIE", "deleted": "2026-12-05 08:00:00"}
# a later delivery (another id_webhook_data) in which the bank has removed transaction 100
REMOVED = SYNCED | {
    "id_webhook_data": 43,
    "connection": SYNCED["connection"] | {"accounts": [SYNCED["connection"]["accounts"][0] | {"transactions": [GONE]}]},
}


def edit(eid, kind, item, value=None, op="set", made_at=MADE):
    field = "category" if kind == "transaction" else "data"
    e = {"id": eid, "kind": kind, "item": item, "field": field, "op": op, "made_at": made_at}
    if op == "set":
        e["value"] = value
    return e


def cat(eid, item, value=None, op="set"):
    return edit(eid, "category", item, value, op)


def tx(eid, item, value=None, op="set"):
    return edit(eid, "transaction", item, value, op)


def budget(eid, item, value=None, op="set", made_at=MADE):
    return edit(eid, "budget", item, value, op, made_at)


def rejected(eid, reason, **more):
    return {"id": eid, "status": "rejected", "reason": reason} | more


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "state.db")
    s.ingest("CONNECTION_SYNCED", SYNCED, 30)  # account 11 with transactions 100 and 101
    assert [r["status"] for r in s.apply_edits([cat("c1", "food", FOOD), cat("c2", "groceries", GROCERIES)])] == [
        "applied",
        "applied",
    ]
    return s


def current(store):
    return {(r["kind"], r["item"]): (r["value"], r["source"]) for r in store.user_data(0, 1000)["rows"]}


# --- category.data


def test_categories_are_stored_whole_and_served(store):
    assert current(store) == {("category", "food"): (FOOD, "iphone"), ("category", "groceries"): (GROCERIES, "iphone")}


def test_renaming_keeps_the_id_and_what_refers_to_it(store):
    store.apply_edits([tx("t", 100, "groceries"), budget("b", "groceries", BUDGET)])
    renamed = GROCERIES | {"label": "Supermarket"}
    assert store.apply_edits([cat("r", "groceries", renamed)]) == [{"id": "r", "status": "applied"}]
    got = current(store)
    assert got[("category", "groceries")] == (renamed, "iphone")
    assert got[("transaction", 100)] == ("groceries", "iphone")
    assert got[("budget", "groceries")] == (BUDGET, "iphone")


def test_a_child_can_move_to_another_parent_or_become_a_parent(store):
    res = store.apply_edits(
        [
            cat("a", "home", {"label": "Home", "kind": "spending"}),
            cat("b", "groceries", GROCERIES | {"parent": "home"}),
            cat("c", "groceries", {"label": "Groceries", "kind": "spending"}),
            cat("d", "food", FOOD | {"parent": "groceries"}),
        ]
    )
    assert [r["status"] for r in res] == ["applied"] * 4
    assert current(store)[("category", "food")][0]["parent"] == "groceries"


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("Food", "bad value"),
        (["Food"], "bad value"),
        (None, "bad value"),
        ({"label": "Food"}, "missing key"),
        ({"kind": "spending"}, "missing key"),
        (FOOD | {"colour": "red"}, "unknown key"),
        (FOOD | {"label": ""}, "bad value"),
        (FOOD | {"label": "   "}, "bad value"),
        (FOOD | {"label": "x" * 101}, "bad value"),
        (FOOD | {"label": 3}, "bad value"),
        (FOOD | {"kind": "transfer"}, "bad value"),
        (FOOD | {"kind": None}, "bad value"),
        (FOOD | {"kind": ["spending"]}, "bad value"),
        (FOOD | {"parent": None}, "bad value"),
        (FOOD | {"parent": 3}, "bad value"),
        (FOOD | {"parent": "no such id!"}, "bad value"),
        (FOOD | {"parent": ["food"]}, "bad value"),
        (FOOD | {"parent": "new"}, "parent is the category itself"),
        (FOOD | {"parent": "nowhere"}, "unknown parent"),
        (FOOD | {"parent": "groceries"}, "parent is itself a child"),
    ],
)
def test_bad_category_is_refused(store, value, reason):
    assert store.apply_edits([cat("bad", "new", value)]) == [rejected("bad", reason)]
    assert ("category", "new") not in current(store)


def test_a_parent_with_children_cannot_become_a_child(store):
    store.apply_edits([cat("a", "home", {"label": "Home", "kind": "spending"})])
    assert store.apply_edits([cat("bad", "food", FOOD | {"parent": "home"})]) == [
        rejected("bad", "more than two levels")
    ]
    assert current(store)[("category", "food")] == (FOOD, "iphone")


def test_a_deleted_category_is_not_a_parent(store):
    res = store.apply_edits(
        [
            cat("a", "home", {"label": "Home", "kind": "spending"}),
            cat("b", "home", op="clear"),
            cat("c", "rent", {"label": "Rent", "kind": "spending", "parent": "home"}),
        ]
    )
    assert res[1:] == [{"id": "b", "status": "applied"}, rejected("c", "unknown parent")]


@pytest.mark.parametrize("item", [11, "", "a b", "x" * 65, None, True, ["food"]])
def test_category_id_must_be_a_client_id(store, item):
    assert store.apply_edits([cat("bad", item, FOOD)]) == [rejected("bad", "unknown item")]


# --- transaction.category


def test_manual_category_is_pinned_and_cleared(store):
    assert store.apply_edits([tx("a", 100, "groceries")]) == [{"id": "a", "status": "applied"}]
    assert current(store)[("transaction", 100)] == ("groceries", "iphone")
    store.apply_edits([tx("b", 100, "food")])
    assert current(store)[("transaction", 100)] == ("food", "iphone")
    assert store.apply_edits([tx("c", 100, op="clear")]) == [{"id": "c", "status": "applied"}]
    assert current(store)[("transaction", 100)] == (None, None)


def test_manual_category_survives_a_resync(store):
    store.apply_edits([tx("a", 100, "groceries")])
    store.ingest("CONNECTION_SYNCED", SYNCED | {"id_webhook_data": 43}, 30)
    assert current(store)[("transaction", 100)] == ("groceries", "iphone")


@pytest.mark.parametrize(
    ("item", "value", "reason"),
    [
        (999, "food", "unknown item"),
        ("100", "food", "unknown item"),
        (True, "food", "unknown item"),
        (2**63, "food", "unknown item"),
        (11, "food", "unknown item"),  # an account id is not a transaction id
        (100, "nowhere", "unknown category"),
        (100, FOOD, "bad value"),
        (100, 3, "bad value"),
        (100, None, "bad value"),
        (100, "", "bad value"),
        (100, "no such id!", "bad value"),
    ],
)
def test_bad_transaction_category_is_refused(store, item, value, reason):
    assert store.apply_edits([tx("bad", item, value)]) == [rejected("bad", reason)]
    assert not [k for k in current(store) if k[0] == "transaction"]


def test_transaction_field_other_than_category_is_unknown(store):
    e = tx("bad", 100, "food") | {"field": "data"}
    assert store.apply_edits([e]) == [rejected("bad", "unknown kind or field")]


# --- budget.data


def test_budget_is_stored_per_category(store):
    res = store.apply_edits(
        [budget("a", "food", BUDGET), budget("b", "groceries", BUDGET | {"amount": 250.5, "rollover": True})]
    )
    assert [r["status"] for r in res] == ["applied", "applied"]
    got = current(store)
    assert got[("budget", "food")] == (BUDGET, "iphone")
    assert got[("budget", "groceries")] == ({"amount": 250.5, "currency": "EUR", "rollover": True}, "iphone")


def test_budget_changes_are_all_in_the_history(store):
    """`budget.model`: past months keep their amount; the phone reads it from each change and its `made_at`."""
    store.apply_edits(
        [
            budget("a", "food", BUDGET, made_at="2026-10-03T08:00:00+00:00"),
            budget("b", "food", BUDGET | {"amount": 450}, made_at="2026-12-02T08:00:00+00:00"),
            budget("c", "food", op="clear", made_at="2026-12-09T08:00:00+00:00"),
        ]
    )
    rows = [r for r in store.user_data_history(0, 1000)["rows"] if r["kind"] == "budget"]
    assert [(r["item"], r["field"], r["value"], r["made_at"]) for r in rows] == [
        ("food", "data", BUDGET, "2026-10-03T08:00:00+00:00"),
        ("food", "data", BUDGET | {"amount": 450}, "2026-12-02T08:00:00+00:00"),
        ("food", "data", None, "2026-12-09T08:00:00+00:00"),
    ]


def test_same_amount_as_float_is_not_a_change(store):
    store.apply_edits([budget("a", "food", BUDGET), budget("b", "food", BUDGET | {"amount": 400.0})])
    assert len([r for r in store.user_data_history(0, 1000)["rows"] if r["kind"] == "budget"]) == 1


@pytest.mark.parametrize(
    ("item", "value", "reason"),
    [
        ("nowhere", BUDGET, "unknown category"),
        (11, BUDGET, "unknown item"),
        ("no such id!", BUDGET, "unknown item"),
        ("food", 400, "bad value"),
        ("food", None, "bad value"),
        ("food", {"amount": 400, "currency": "EUR"}, "missing key"),
        ("food", BUDGET | {"month": "2026-12"}, "unknown key"),
        ("food", BUDGET | {"amount": -1}, "bad value"),
        ("food", BUDGET | {"amount": "400"}, "bad value"),
        ("food", BUDGET | {"amount": True}, "bad value"),
        ("food", BUDGET | {"amount": None}, "bad value"),
        ("food", BUDGET | {"amount": 10**12 + 1}, "bad value"),
        ("food", BUDGET | {"amount": 10**400}, "bad value"),
        ("food", BUDGET | {"currency": "eur"}, "bad value"),
        ("food", BUDGET | {"currency": "EURO"}, "bad value"),
        ("food", BUDGET | {"currency": 978}, "bad value"),
        ("food", BUDGET | {"rollover": 1}, "bad value"),
        ("food", BUDGET | {"rollover": "yes"}, "bad value"),
        ("food", BUDGET | {"rollover": None}, "bad value"),
    ],
)
def test_bad_budget_is_refused(store, item, value, reason):
    assert store.apply_edits([budget("bad", item, value)]) == [rejected("bad", reason)]
    assert not [k for k in current(store) if k[0] == "budget"]


def test_zero_budget_is_a_budget(store):
    assert store.apply_edits([budget("a", "food", BUDGET | {"amount": 0})]) == [{"id": "a", "status": "applied"}]


def test_clearing_a_budget_never_set_is_applied_and_writes_nothing(store):
    before = store.user_data(0, 1000)["latest"]
    assert store.apply_edits([budget("a", "food", op="clear")]) == [{"id": "a", "status": "applied"}]
    assert store.user_data(0, 1000)["latest"] == before


# --- deleting a category (`category.model`: refused while in use)


def test_unused_category_is_deleted(store):
    assert store.apply_edits([cat("a", "groceries", op="clear")]) == [{"id": "a", "status": "applied"}]
    assert current(store)[("category", "groceries")] == (None, None)
    assert store.apply_edits([cat("b", "food", op="clear")]) == [{"id": "b", "status": "applied"}]


@pytest.mark.parametrize(
    ("use", "item", "counts"),
    [
        ([tx("u", 100, "groceries")], "groceries", {"transactions": 1, "children": 0, "budgets": 0, "rules": 0}),
        ([tx("u", 100, "groceries"), tx("v", 101, "groceries")], "groceries", (2, 0, 0)),
        ([budget("u", "groceries", BUDGET)], "groceries", (0, 0, 1)),
        ([], "food", (0, 1, 0)),
        ([tx("u", 100, "food"), budget("v", "food", BUDGET), tx("w", 101, "groceries")], "food", (1, 1, 1)),
    ],
)
def test_category_in_use_is_not_deleted(store, use, item, counts):
    if isinstance(counts, tuple):
        counts = dict(zip(("transactions", "children", "budgets"), counts, strict=True)) | {"rules": 0}
    store.apply_edits(use)
    before = current(store)
    assert store.apply_edits([cat("del", item, op="clear")]) == [rejected("del", "category in use", in_use=counts)]
    assert current(store) == before


def test_category_is_deleted_once_nothing_uses_it(store):
    store.apply_edits([tx("u", 100, "food"), budget("v", "food", BUDGET)])
    res = store.apply_edits(
        [
            tx("a", 100, "groceries"),  # moved to another category
            budget("b", "food", op="clear"),
            cat("c", "groceries", GROCERIES | {"parent": "other"}),  # refused: the child stays
            cat("d", "food", op="clear"),
            cat("e", "other", {"label": "Other", "kind": "spending"}),
            cat("f", "groceries", GROCERIES | {"parent": "other"}),
            cat("g", "food", op="clear"),
        ]
    )
    assert res[2:4] == [
        rejected("c", "unknown parent"),
        rejected("d", "category in use", in_use={"transactions": 0, "children": 1, "budgets": 0, "rules": 0}),
    ]
    assert res[6] == {"id": "g", "status": "applied"}


def test_refused_deletion_can_be_sent_again_under_the_same_id(store):
    store.apply_edits([budget("u", "groceries", BUDGET)])
    delete = cat("del", "groceries", op="clear")
    assert store.apply_edits([delete])[0]["status"] == "rejected"
    store.apply_edits([budget("v", "groceries", op="clear")])
    assert store.apply_edits([delete]) == [{"id": "del", "status": "applied"}]


def test_deleting_a_category_that_does_not_exist_writes_nothing(store):
    before = store.user_data(0, 1000)["latest"]
    assert store.apply_edits([cat("a", "nowhere", op="clear")]) == [{"id": "a", "status": "applied"}]
    assert store.user_data(0, 1000)["latest"] == before


def test_a_transaction_gone_from_the_bank_does_not_hold_its_category(store):
    """The phone can no longer edit a transaction the bank removed (unknown item): its pin must not block the
    deletion, and must not point to a deleted category if Powens sends the transaction again."""
    store.apply_edits([tx("u", 100, "groceries")])
    store.ingest("CONNECTION_SYNCED", REMOVED, 30)
    assert store.apply_edits([tx("bad", 100, "food")]) == [rejected("bad", "unknown item")]
    assert store.apply_edits([cat("del", "groceries", op="clear")]) == [{"id": "del", "status": "applied"}]
    assert current(store)[("transaction", 100)] == (None, None)
    trace = [r for r in store.edit_log() if r["kind"] == "transaction"][-1]
    assert (trace["old_value"], trace["new_value"], trace["actor"], trace["edit_id"]) == (
        "groceries",
        None,
        "backend",
        "del",
    )


def test_a_pin_on_a_gone_transaction_stays_while_its_category_lives(store):
    store.apply_edits([tx("u", 100, "groceries")])
    store.ingest("CONNECTION_SYNCED", REMOVED, 30)
    store.apply_edits([cat("a", "food", op="clear")])  # refused (a child), nothing swept
    assert current(store)[("transaction", 100)] == ("groceries", "iphone")


# --- nothing computed, and the other kinds are untouched


def test_owner_rules_do_not_touch_categories_or_budgets(store):
    store.apply_edits([tx("u", 100, "groceries"), budget("v", "food", BUDGET)])
    rule = {"match": {"name": "courant"}, "owner": "me", "share": 100}
    res = store.apply_edits([edit("r", "rule", "r1", rule)])
    assert res[0]["status"] == "applied"
    got = current(store)
    assert got[("transaction", 100)] == ("groceries", "iphone")
    assert got[("budget", "food")] == (BUDGET, "iphone")
    assert got[("category", "food")] == (FOOD, "iphone")


@pytest.fixture
def client(tmp_path):
    c = TestClient(create_app(settings(tmp_path)))
    Store(tmp_path / "powens.sqlite3").ingest("CONNECTION_SYNCED", SYNCED, 30)
    return c


def test_api_round_trip(client):
    edits = [
        cat("c1", "food", FOOD),
        cat("c2", "salary", SALARY),
        tx("t1", 100, "food"),
        tx("t2", 101, "salary"),
        budget("b1", "food", BUDGET),
        cat("d1", "food", op="clear"),
    ]
    r = client.post("/api/edits", json={"edits": edits}, headers=MTLS)
    assert r.status_code == 200
    results = r.json()["results"]
    assert [x["status"] for x in results] == ["applied"] * 5 + ["rejected"]
    assert results[5] == rejected(
        "d1", "category in use", in_use={"transactions": 1, "children": 0, "budgets": 1, "rules": 0}
    )
    rows = client.get("/api/user-data", headers=MTLS).json()["rows"]
    assert [(x["kind"], x["item"], x["field"], x["value"]) for x in rows] == [
        ("category", "food", "data", FOOD),
        ("category", "salary", "data", SALARY),
        ("transaction", 100, "category", "food"),
        ("transaction", 101, "category", "salary"),
        ("budget", "food", "data", BUDGET),
    ]


def test_no_budget_route(client):
    """`budget.compute`: the phone computes; the backend serves no derived figure."""
    assert client.get("/api/budget?month=2026-12", headers=MTLS).status_code == 404


# --- review round 1 (PR #48)


def test_a_batch_is_applied_in_order(store):
    """Each edit sees the state left by the edits before it in the same batch."""
    created = store.apply_edits(
        [
            cat("p", "home", {"label": "Home", "kind": "spending"}),
            cat("c", "rent", {"label": "Rent", "kind": "spending", "parent": "home"}),
            budget("b", "rent", BUDGET),
            tx("t", 101, "rent"),
        ]
    )
    assert [r["status"] for r in created] == ["applied"] * 4
    # the parent cannot go while its child, budget and pin hold it; they go first, in the same batch
    deleted = store.apply_edits(
        [
            tx("t-", 101, op="clear"),
            budget("b-", "rent", op="clear"),
            cat("c-", "rent", op="clear"),
            cat("p-", "home", op="clear"),
        ]
    )
    assert [r["status"] for r in deleted] == ["applied"] * 4
    got = current(store)
    assert got[("category", "home")][0] is None and got[("category", "rent")][0] is None


def test_budget_amount_has_an_upper_bound(store):
    assert store.apply_edits([budget("ok", "food", BUDGET | {"amount": 10**12})])[0]["status"] == "applied"
    assert store.apply_edits([budget("big", "food", BUDGET | {"amount": 10**12 + 1})]) == [rejected("big", "bad value")]
