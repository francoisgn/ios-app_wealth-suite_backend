"""#5 lot 2: category rules and their order, written through the write API (#11) as `category_rule.data`.

Decisions (app repository docs/DECISIONS.md): `category.rules` (an order set by the user, first match wins, an
incoherent rule refused: bad value, no condition, unknown category or account), `budget.compute` (the phone applies
the rules: nothing here is derived), `category.model` (a category in use is not deleted).
"""

import pytest
from starlette.testclient import TestClient
from test_app import MTLS, SYNCED, settings
from test_budget import FOOD, GROCERIES, MADE, cat, current, edit, rejected, tx

from powens_webhook.server import create_app
from powens_webhook.store import Store

MATCH = {"description": "CARREFOUR"}
ACTIONS = {"category": "groceries"}
RULE = {"match": MATCH, "actions": ACTIONS, "position": "a0"}
FULL = {
    "match": {
        "description": {"text": "PGE.*WEB", "regex": True},
        "amount": {"over": -200, "under": -10.5},
        "account": 11,
    }
    | {"owner": "joint"},
    "actions": {"category": "food", "payee": "PG&E", "tags": ["bills", "home"], "transfer": True}
    | {"out_of_spending": True},
    "position": "Zz9",
}


def rule(eid, item, value=None, op="set", **changes):
    """A `category_rule.data` edit; `changes` replace top-level keys of the value (`position="b"`)."""
    return edit(eid, "category_rule", item, value | changes if changes else value, op)


def applied(eid):
    return {"id": eid, "status": "applied"}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "state.db")
    s.ingest("CONNECTION_SYNCED", SYNCED, 30)  # account 11 with transactions 100 and 101
    assert s.apply_edits([cat("c1", "food", FOOD), cat("c2", "groceries", GROCERIES)]) == [applied("c1"), applied("c2")]
    return s


def rules(store):
    return {k[1]: v[0] for k, v in current(store).items() if k[0] == "category_rule" and v[0] is not None}


# --- stored whole and served


def test_rule_is_stored_whole_and_served(store):
    assert store.apply_edits([rule("r1", "r-a", RULE), rule("r2", "r-b", FULL)]) == [applied("r1"), applied("r2")]
    got = current(store)
    assert got[("category_rule", "r-a")] == (RULE, "iphone")
    assert got[("category_rule", "r-b")] == (FULL, "iphone")


@pytest.mark.parametrize(
    "match",
    [
        {"description": "x"},
        {"description": {"text": "x"}},
        {"description": {"text": "(", "regex": False}},
        {"description": {"text": "^SEPA .*(EDF|ENGIE)$", "regex": True}},
        {"description": {"text": "x" * 200, "regex": True}},
        {"amount": {"over": 10}},
        {"amount": {"under": 0}},
        {"amount": {"over": -(10**12), "under": 10**12}},
        {"amount": {"over": 10, "under": 10}},
        {"amount": {"over": -50, "under": -50}},
        {"account": 11},
        {"owner": "me"},
        {"owner": "partner"},
    ],
)
def test_each_condition_alone_is_enough(store, match):
    assert store.apply_edits([rule("r", "r-a", RULE, match=match)]) == [applied("r")]
    assert rules(store)["r-a"]["match"] == match


@pytest.mark.parametrize(
    "actions",
    [
        {"category": "food"},
        {"payee": "PG&E"},
        {"tags": ["a"]},
        {"tags": [str(i) for i in range(20)]},
        {"transfer": True},
        {"out_of_spending": True},
    ],
)
def test_each_action_alone_is_enough(store, actions):
    assert store.apply_edits([rule("r", "r-a", RULE, actions=actions)]) == [applied("r")]
    assert rules(store)["r-a"]["actions"] == actions


def test_nothing_is_computed_from_a_rule(store):
    """`budget.compute`: the rule matches transaction 100's account, yet no transaction gets a category here."""
    before = {k: v for k, v in current(store).items() if k[0] != "category_rule"}
    store.apply_edits([rule("r", "r-a", RULE, match={"account": 11})])
    assert {k: v for k, v in current(store).items() if k[0] != "category_rule"} == before
    assert [(r["kind"], r["actor"]) for r in store.user_data_history(0, 1000)["rows"]][2:] == [
        ("category_rule", "iphone")
    ]


def test_same_amount_as_float_is_not_a_change(store):
    store.apply_edits([rule("r1", "r-a", RULE, match={"amount": {"over": 50}})])
    seq = store.user_data(0, 1000)["latest"]
    assert store.apply_edits([rule("r2", "r-a", RULE, match={"amount": {"over": 50.0}})]) == [applied("r2")]
    assert store.user_data(0, 1000)["latest"] == seq
    assert rules(store)["r-a"]["match"] == {"amount": {"over": 50}}


def test_clear_removes_the_rule_and_frees_its_position(store):
    store.apply_edits([rule("r1", "r-a", RULE)])
    assert store.apply_edits([rule("r2", "r-a", op="clear"), rule("r3", "r-b", RULE)]) == [applied("r2"), applied("r3")]
    assert rules(store) == {"r-b": RULE}
    assert current(store)[("category_rule", "r-a")] == (None, None)


def test_owner_rules_and_category_rules_do_not_mix(store):
    """`rule.data` stays the owner rule: same client id, two rules, and a category rule assigns no account."""
    owner_rule = {"match": {"name": "Compte"}, "owner": "me", "share": 100}
    res = store.apply_edits([edit("o", "rule", "r-a", owner_rule), rule("r", "r-a", RULE)])
    assert [r["status"] for r in res] == ["applied", "applied"]
    got = current(store)
    assert got[("rule", "r-a")] == (owner_rule, "iphone")
    assert got[("category_rule", "r-a")] == (RULE, "iphone")
    assert store.apply_edits([edit("x", "rule", "r-b", RULE)]) == [rejected("x", "unknown key")]
    assert store.apply_edits([rule("y", "r-c", owner_rule)]) == [rejected("y", "unknown key")]


# --- refusals that need no state


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("groceries", "bad value"),
        (None, "bad value"),
        ([RULE], "bad value"),
        ({"match": MATCH, "actions": ACTIONS}, "missing key"),
        ({"match": MATCH, "position": "a0"}, "missing key"),
        ({"actions": ACTIONS, "position": "a0"}, "missing key"),
        (RULE | {"owner": "me"}, "unknown key"),
        (RULE | {"match": {}}, "no condition"),
        (RULE | {"match": []}, "bad value"),
        (RULE | {"match": None}, "bad value"),
        (RULE | {"match": {"wording": "x"}}, "unknown key"),
        (RULE | {"match": {"description": ""}}, "bad value"),
        (RULE | {"match": {"description": "  "}}, "bad value"),
        (RULE | {"match": {"description": "x" * 101}}, "bad value"),
        (RULE | {"match": {"description": 5}}, "bad value"),
        (RULE | {"match": {"payee": "PGE"}}, "unknown key"),
        (RULE | {"match": {"description": "x", "payee": "PGE"}}, "unknown key"),
        (RULE | {"match": {"description": {"text": "x", "regex": "yes"}}}, "bad value"),
        (RULE | {"match": {"description": {"text": "x", "regex": 1}}}, "bad value"),
        (RULE | {"match": {"description": {"regex": True}}}, "missing key"),
        (RULE | {"match": {"description": {"text": "x", "flags": "i"}}}, "unknown key"),
        (RULE | {"match": {"description": {"text": "  "}}}, "bad value"),
        (RULE | {"match": {"description": {"text": "x" * 101}}}, "bad value"),
        (RULE | {"match": {"description": {"text": "x" * 201, "regex": True}}}, "bad value"),
        (RULE | {"match": {"description": {"text": "(", "regex": True}}}, "bad value"),
        (RULE | {"match": {"description": {"text": "[a-", "regex": True}}}, "bad value"),
        (RULE | {"match": {"description": {"text": "*x", "regex": True}}}, "bad value"),
        (RULE | {"match": {"amount": 10}}, "bad value"),
        (RULE | {"match": {"amount": {}}}, "bad value"),
        (RULE | {"match": {"amount": {"over": "10"}}}, "bad value"),
        (RULE | {"match": {"amount": {"over": True}}}, "bad value"),
        (RULE | {"match": {"amount": {"under": None}}}, "bad value"),
        (RULE | {"match": {"amount": {"over": 10**12 + 1}}}, "bad value"),
        (RULE | {"match": {"amount": {"under": -(10**12) - 1}}}, "bad value"),
        (RULE | {"match": {"amount": {"over": 10, "under": 5}}}, "bad value"),
        (RULE | {"match": {"amount": {"over": 10, "above": 5}}}, "unknown key"),
        (RULE | {"match": {"account": "11"}}, "bad value"),
        (RULE | {"match": {"account": 11.5}}, "bad value"),
        (RULE | {"match": {"account": True}}, "bad value"),
        (RULE | {"match": {"owner": "child"}}, "bad value"),
        (RULE | {"match": {"owner": ["me"]}}, "bad value"),
        (RULE | {"actions": {}}, "no action"),
        (RULE | {"actions": "groceries"}, "bad value"),
        (RULE | {"actions": {"label": "x"}}, "unknown key"),
        (RULE | {"actions": {"category": "not an id"}}, "bad value"),
        (RULE | {"actions": {"category": 5}}, "bad value"),
        (RULE | {"actions": {"category": None}}, "bad value"),
        (RULE | {"actions": {"payee": " "}}, "bad value"),
        (RULE | {"actions": {"payee": "x" * 101}}, "bad value"),
        (RULE | {"actions": {"tags": []}}, "bad value"),
        (RULE | {"actions": {"tags": "bills"}}, "bad value"),
        (RULE | {"actions": {"tags": ["bills", ""]}}, "bad value"),
        (RULE | {"actions": {"tags": ["bills", 5]}}, "bad value"),
        (RULE | {"actions": {"tags": ["bills", "bills"]}}, "bad value"),
        (RULE | {"actions": {"tags": [str(i) for i in range(21)]}}, "bad value"),
        (RULE | {"actions": {"transfer": False}}, "bad value"),
        (RULE | {"actions": {"transfer": 1}}, "bad value"),
        (RULE | {"actions": {"out_of_spending": False}}, "bad value"),
        (RULE | {"actions": {"out_of_spending": "yes"}}, "bad value"),
        (RULE | {"position": ""}, "bad value"),
        (RULE | {"position": 1}, "bad value"),
        (RULE | {"position": None}, "bad value"),
        (RULE | {"position": "a-0"}, "bad value"),
        (RULE | {"position": "a 0"}, "bad value"),
        (RULE | {"position": "é"}, "bad value"),
        (RULE | {"position": "a" * 65}, "bad value"),
    ],
)
def test_bad_rule_is_refused(store, value, reason):
    assert store.apply_edits([rule("r", "r-a", value)]) == [rejected("r", reason)]
    assert rules(store) == {}


@pytest.mark.parametrize("item", ["", "has space", "x" * 65, 12, None])
def test_rule_id_must_be_a_client_id(store, item):
    assert store.apply_edits([rule("r", item, RULE)]) == [rejected("r", "unknown item")]


def test_rule_field_other_than_data_is_unknown(store):
    assert store.apply_edits([rule("ok", "r-a", RULE)]) == [applied("ok")]
    e = rule("r", "r-b", RULE, position="b") | {"field": "order"}
    assert store.apply_edits([e]) == [rejected("r", "unknown kind or field")]


# --- refusals against the host's state (`category.rules`: unknown category or account)


def test_unknown_category_is_refused(store):
    assert store.apply_edits([rule("r", "r-a", RULE, actions={"category": "nope"})]) == [
        rejected("r", "unknown category")
    ]
    store.apply_edits([cat("d", "groceries", op="clear")])
    assert store.apply_edits([rule("r2", "r-a", RULE)]) == [rejected("r2", "unknown category")]
    assert rules(store) == {}


def test_unknown_account_is_refused(store):
    assert store.apply_edits([rule("r", "r-a", RULE, match={"account": 999})]) == [rejected("r", "unknown account")]
    assert store.apply_edits([rule("r2", "r-a", RULE, match={"account": 2**63})]) == [rejected("r2", "unknown account")]
    assert rules(store) == {}


def test_a_rule_survives_its_account_and_is_refused_when_written_again(store):
    """The bank side removes accounts without asking: the rule stays as written (the phone sees the account gone),
    and writing it again with that account is refused."""
    on_account = RULE | {"match": {"account": 11}}
    store.apply_edits([rule("r", "r-a", on_account)])
    store.ingest("CONNECTION_DELETED", {"id_webhook_data": 77, "connection": {"id": SYNCED["connection"]["id"]}}, 30)
    assert store.accounts() == []
    assert rules(store) == {"r-a": on_account}
    assert store.apply_edits([rule("r2", "r-a", on_account, position="b")]) == [rejected("r2", "unknown account")]
    assert store.apply_edits([rule("r3", "r-a", RULE, position="b")]) == [applied("r3")]


def test_a_category_named_by_a_rule_is_in_use(store):
    store.apply_edits([rule("r1", "r-a", RULE), rule("r2", "r-b", RULE, position="a1")])
    before = current(store)
    assert store.apply_edits([cat("d", "groceries", op="clear")]) == [
        rejected("d", "category in use", in_use={"transactions": 0, "children": 0, "budgets": 0, "rules": 2})
    ]
    assert current(store) == before
    res = store.apply_edits(
        [rule("r3", "r-a", op="clear"), rule("r4", "r-b", RULE, actions={"transfer": True}, position="a1")]
        + [cat("d", "groceries", op="clear")]
    )
    assert res == [applied("r3"), applied("r4"), applied("d")]


def test_a_rule_without_category_uses_none(store):
    no_category = {"payee": "groceries", "tags": ["groceries"]}
    assert store.apply_edits([rule("r1", "r-a", RULE, actions=no_category)]) == [applied("r1")]
    assert store.apply_edits([cat("d", "groceries", op="clear")]) == [applied("d")]


# --- the order (`category.rules`: set by the user, first match wins): one position per rule, never shared


def test_order_is_the_positions_compared_as_ascii(store):
    positions = {"r-1": "a", "r-2": "Z", "r-3": "a0", "r-4": "9", "r-5": "B"}
    res = store.apply_edits([rule(f"e{i}", rid, RULE, position=p) for i, (rid, p) in enumerate(positions.items())])
    assert [r["status"] for r in res] == ["applied"] * 5
    served = sorted(rules(store).items(), key=lambda kv: kv[1]["position"])
    assert [rid for rid, _ in served] == ["r-4", "r-5", "r-2", "r-1", "r-3"]


def test_moving_a_rule_is_one_edit_and_leaves_the_others(store):
    store.apply_edits([rule("e1", "r-a", RULE, position="a"), rule("e2", "r-b", FULL, position="b")])
    store.apply_edits([rule("e3", "r-c", RULE, position="c")])
    seq = store.user_data(0, 1000)["latest"]
    assert store.apply_edits([rule("m", "r-c", RULE, position="aV")]) == [applied("m")]
    changed = store.user_data(seq, 1000)["rows"]
    assert [(r["kind"], r["item"], r["value"]["position"]) for r in changed] == [("category_rule", "r-c", "aV")]
    assert {rid: v["position"] for rid, v in rules(store).items()} == {"r-a": "a", "r-b": "b", "r-c": "aV"}


def test_a_position_another_rule_holds_is_refused(store):
    store.apply_edits([rule("e1", "r-a", RULE, position="a"), rule("e2", "r-b", RULE, position="b")])
    assert store.apply_edits([rule("n", "r-c", FULL, position="a")]) == [rejected("n", "position taken by rule r-a")]
    assert store.apply_edits([rule("m", "r-b", RULE, position="a")]) == [rejected("m", "position taken by rule r-a")]
    assert {rid: v["position"] for rid, v in rules(store).items()} == {"r-a": "a", "r-b": "b"}


def test_positions_differing_by_case_are_two_positions(store):
    res = store.apply_edits([rule("e1", "r-a", RULE, position="a"), rule("e2", "r-b", RULE, position="A")])
    assert res == [applied("e1"), applied("e2")]


def test_a_rule_rewritten_keeps_its_own_position(store):
    store.apply_edits([rule("e1", "r-a", RULE)])
    assert store.apply_edits([rule("e2", "r-a", FULL, position=RULE["position"])]) == [applied("e2")]
    assert rules(store) == {"r-a": FULL | {"position": RULE["position"]}}


def test_two_rules_swap_through_a_free_position_in_one_batch(store):
    store.apply_edits([rule("e1", "r-a", RULE, position="a"), rule("e2", "r-b", RULE, position="b")])
    res = store.apply_edits([rule("s1", "r-a", RULE, position="c"), rule("s2", "r-b", RULE, position="a")])
    assert res == [applied("s1"), applied("s2")]


def test_same_conditions_twice_are_accepted(store):
    """Unlike owner rules (`backend.rules`), an overlap is resolved by the order, not refused."""
    res = store.apply_edits([rule("e1", "r-a", RULE), rule("e2", "r-b", RULE, actions={"category": "food"})])
    assert res[0] == applied("e1")
    assert res[1] == rejected("e2", "position taken by rule r-a")
    other = rule("e3", "r-b", RULE, actions={"category": "food"}, position="a1")
    assert store.apply_edits([other]) == [applied("e3")]


def test_offline_replay_is_idempotent(store):
    """The queue is sent again after a lost answer: nothing moves, nothing is refused as taken."""
    batch = [rule("e1", "r-a", RULE, position="a"), rule("e2", "r-b", RULE, position="b")]
    batch += [rule("e3", "r-a", RULE, position="c"), rule("e4", "r-b", op="clear")]
    assert [r["status"] for r in store.apply_edits(batch)] == ["applied"] * 4
    seq = store.user_data(0, 1000)["latest"]
    assert [r["status"] for r in store.apply_edits(batch)] == ["duplicate"] * 4
    assert store.user_data(0, 1000)["latest"] == seq
    assert rules(store) == {"r-a": RULE | {"position": "c"}}


def test_a_manual_category_does_not_need_a_rule_and_is_not_touched_by_one(store):
    store.apply_edits([tx("t", 100, "food")])
    assert store.apply_edits([rule("r", "r-a", RULE, match={"account": 11})]) == [applied("r")]
    assert current(store)[("transaction", 100)] == ("food", "iphone")
    assert ("transaction", 101) not in current(store)


# --- through the API


@pytest.fixture
def client(tmp_path):
    c = TestClient(create_app(settings(tmp_path)))
    Store(tmp_path / "powens.sqlite3").ingest("CONNECTION_SYNCED", SYNCED, 30)
    return c


def test_api_round_trip(client):
    edits = [
        cat("c1", "food", FOOD),
        rule("r1", "r-a", FULL),
        rule("r2", "r-b", RULE, actions={"category": "food"}, position="Zz9"),
        rule("r3", "r-b", RULE, actions={"category": "food"}, position="a"),
        rule("r4", "r-c", RULE),
        cat("d1", "food", op="clear"),
    ]
    r = client.post("/api/edits", json={"edits": edits}, headers=MTLS)
    assert r.status_code == 200
    assert r.json()["results"] == [
        applied("c1"),
        applied("r1"),
        rejected("r2", "position taken by rule r-a"),
        applied("r3"),
        rejected("r4", "unknown category"),
        rejected("d1", "category in use", in_use={"transactions": 0, "children": 0, "budgets": 0, "rules": 2}),
    ]
    rows = client.get("/api/user-data", headers=MTLS).json()["rows"]
    assert [(x["kind"], x["item"], x["field"], x["value"], x["source"]) for x in rows] == [
        ("category", "food", "data", FOOD, "iphone"),
        ("category_rule", "r-a", "data", FULL, "iphone"),
        ("category_rule", "r-b", "data", RULE | {"actions": {"category": "food"}, "position": "a"}, "iphone"),
    ]
    history = client.get("/api/user-data/history", headers=MTLS).json()["rows"]
    assert [(x["kind"], x["item"], x["made_at"]) for x in history][1:] == [
        ("category_rule", "r-a", MADE),
        ("category_rule", "r-b", MADE),
    ]
