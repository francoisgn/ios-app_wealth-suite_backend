"""#72: a property (`property.data`): its value, surface and credits, kept like the other edits, never computed on."""

import copy

import pytest
from starlette.testclient import TestClient
from test_app import MTLS, SYNCED, settings
from test_edits import current, feed

from powens_webhook.server import create_app
from powens_webhook.store import Store

MADE = "2026-12-30T09:00:00+00:00"
CREDITS = [
    {"id": 14, "name": "Pret", "type": "loan", "balance": -150000, "currency": {"id": "EUR"}},
    {"id": 15, "name": "Pret travaux", "type": "loan", "balance": -5000, "currency": {"id": "EUR"}},
    {"id": 16, "name": "Revolving", "type": "revolvingcredit", "balance": -300, "currency": {"id": "EUR"}},
]
HOME = {
    "label": "Home",
    "currency": "EUR",
    "purchase_value": 300000,
    "market_value": 360000,
    "surface_m2": 80.5,
    "credits": [14, 15],
}
MINIMAL = {"label": "Garage", "currency": "EUR", "purchase_value": 20000, "credits": []}


def with_credits():
    payload = copy.deepcopy(SYNCED)
    payload["connection"]["accounts"] += copy.deepcopy(CREDITS)
    return payload


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "state.db")
    s.ingest("CONNECTION_SYNCED", with_credits(), 30)
    return s


def prop(eid, item="home", value=HOME, op="set", made_at=MADE):
    e = {"id": eid, "kind": "property", "item": item, "field": "data", "op": op, "made_at": made_at}
    return e | ({"value": value} if op == "set" else {})


def without(key):
    return {k: v for k, v in HOME.items() if k != key}


def rejected(eid, reason, **more):
    return {"id": eid, "status": "rejected", "reason": reason} | more


@pytest.mark.parametrize(
    "value",
    [
        HOME,
        MINIMAL,
        without("market_value"),
        without("surface_m2"),
        HOME | {"credits": [16]},
        HOME | {"purchase_value": 0, "market_value": 0},
        HOME | {"label": "x" * 100},
        HOME | {"share": 60},
        HOME | {"share": 60, "credits_share": 50},
        HOME | {"share": 1, "credits_share": 100},
        HOME | {"share": 33.33},
    ],
)
def test_a_property_is_served_whole(store, value):
    assert store.apply_edits([prop("e1", value=value)]) == [{"id": "e1", "status": "applied"}]
    assert current(store) == {("property", "home", "data"): (value, "iphone")}, "as written, nothing computed"


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        *[
            (HOME | {key: bad}, "bad value")
            for key in ("share", "credits_share")
            for bad in (0, 0.99, 100.01, -60, "60", True, None)
        ],
        (without("label"), "missing key"),
        (without("currency"), "missing key"),
        (without("purchase_value"), "missing key"),
        (without("credits"), "missing key"),
        (HOME | {"rent": 900}, "unknown key"),
        ("Home", "bad value"),
        (None, "bad value"),
        (HOME | {"label": ""}, "bad value"),
        (HOME | {"label": "  \u200b"}, "bad value"),
        (HOME | {"label": "x" * 101}, "bad value"),
        (HOME | {"label": 3}, "bad value"),
        (HOME | {"currency": "euro"}, "bad value"),
        (HOME | {"currency": None}, "bad value"),
        (HOME | {"purchase_value": -1}, "bad value"),
        (HOME | {"purchase_value": None}, "bad value"),
        (HOME | {"purchase_value": True}, "bad value"),
        (HOME | {"purchase_value": "300000"}, "bad value"),
        (HOME | {"purchase_value": 10**12 + 1}, "bad value"),
        (HOME | {"purchase_value": float("nan")}, "bad value"),
        (HOME | {"market_value": -1}, "bad value"),
        (HOME | {"market_value": None}, "bad value"),
        (HOME | {"market_value": 10**12 + 1}, "bad value"),
        (HOME | {"surface_m2": -1}, "bad value"),
        (HOME | {"surface_m2": 0}, "bad value"),
        (HOME | {"surface_m2": None}, "bad value"),
        (HOME | {"surface_m2": 10**6 + 1}, "bad value"),
        (HOME | {"credits": None}, "bad value"),
        (HOME | {"credits": 14}, "bad value"),
        (HOME | {"credits": ["14"]}, "bad value"),
        (HOME | {"credits": [True]}, "bad value"),
        (HOME | {"credits": [14.5]}, "bad value"),
        (HOME | {"credits": [2**63]}, "bad value"),
        (HOME | {"credits": [14, 14]}, "bad value"),
        (HOME | {"credits": list(range(51))}, "bad value"),
    ],
)
def test_an_invalid_property_is_refused_and_nothing_is_stored(store, value, reason):
    assert store.apply_edits([prop("e1", value=value)]) == [rejected("e1", reason)]
    assert feed(store) == []


@pytest.mark.parametrize("item", ["", "a b", "x" * 65, 11, None])
def test_a_malformed_client_id_is_refused(store, item):
    assert store.apply_edits([prop("e1", item=item)]) == [rejected("e1", "unknown item")]


def test_a_credit_this_backend_does_not_hold_is_refused(store):
    res = store.apply_edits([prop("e1", value=HOME | {"credits": [14, 999]})])
    assert res == [rejected("e1", "unknown account", credit=999)]
    assert feed(store) == []


def test_a_credit_of_another_powens_user_is_refused_as_unknown(tmp_path):
    path = tmp_path / "state.db"
    Store(path).ingest("CONNECTION_SYNCED", with_credits(), 30)  # stored for user 7
    store = Store(path, current_user=lambda: 8)
    assert store.apply_edits([prop("e1")]) == [rejected("e1", "unknown account", credit=14)]


def test_an_account_that_is_not_a_credit_is_refused(store):
    res = store.apply_edits([prop("e1", value=HOME | {"credits": [14, 11]})])
    assert res == [rejected("e1", "not a credit", credit=11)]


def test_a_credit_is_on_one_property_at_most(store):
    res = store.apply_edits([prop("e1"), prop("e2", "flat", MINIMAL | {"credits": [16, 15]})])
    assert res[1] == rejected("e2", "credit already on another property", credit=15, property="home")
    assert set(current(store)) == {("property", "home", "data")}


def test_a_property_is_not_compared_with_itself(store):
    res = store.apply_edits([prop("e1"), prop("e2", value=HOME | {"market_value": 370000})])
    assert [r["status"] for r in res] == ["applied", "applied"]


@pytest.mark.parametrize("release", [prop("e2", op="clear"), prop("e2", value=HOME | {"credits": [14]})])
def test_a_released_credit_can_go_to_another_property(store, release):
    """Deleting the property, or writing it again without the credit, frees it."""
    res = store.apply_edits([prop("e1"), release, prop("e3", "flat", MINIMAL | {"credits": [15]})])
    assert [r["status"] for r in res] == ["applied"] * 3


def test_clear_removes_the_property(store):
    store.apply_edits([prop("e1"), prop("e2", op="clear")])
    assert current(store) == {("property", "home", "data"): (None, None)}


def test_a_closed_credit_stays_on_its_property(store):
    """Powens disables a repaid loan: the property that names it can still be edited."""
    store.apply_edits([prop("e1")])
    store.ingest("ACCOUNT_DISABLED", {"id_webhook_data": 43, "id": 14}, 30)
    assert store.apply_edits([prop("e2", value=HOME | {"label": "House"})])[0]["status"] == "applied"


def test_a_vanished_credit_has_to_be_dropped_to_write_the_property_again(store):
    store.apply_edits([prop("e1")])
    store.ingest("CONNECTION_DELETED", {"id_webhook_data": 43, "id": 3}, 30)
    assert current(store)[("property", "home", "data")][0] == HOME, "the property stays as written"
    res = store.apply_edits([prop("e2"), prop("e3", value=HOME | {"credits": []})])
    assert res == [rejected("e2", "unknown account", credit=14), {"id": "e3", "status": "applied"}]


def test_every_change_is_in_the_history(store):
    store.apply_edits(
        [
            prop("e1", made_at="2026-06-30T09:00:00+02:00"),
            prop("e2", value=HOME | {"market_value": 370000}),
            prop("e3", op="clear"),
        ]
    )
    rows = store.user_data_history(0, 1000)["rows"]
    assert [r["value"] and r["value"]["market_value"] for r in rows] == [360000, 370000, None]
    assert [r["made_at"] for r in rows] == ["2026-06-30T09:00:00+02:00", MADE, MADE]
    assert {(r["kind"], r["item"], r["field"], r["actor"]) for r in rows} == {("property", "home", "data", "iphone")}


def test_replay_is_a_duplicate(store):
    store.apply_edits([prop("e1")])
    assert store.apply_edits([prop("e1")]) == [{"id": "e1", "status": "duplicate"}]


def test_manual_items_and_totals_are_untouched(store):
    before = store.summary()
    store.apply_edits([prop("e1")])
    assert store.summary() == before


def test_api_round_trip(tmp_path):
    app = create_app(settings(tmp_path))
    client = TestClient(app)
    edits = {"edits": [prop("e1", value=MINIMAL)]}
    assert client.post("/api/edits", json=edits, headers=MTLS).json() == {
        "results": [{"id": "e1", "status": "applied"}]
    }
    rows = client.get("/api/user-data", headers=MTLS).json()["rows"]
    assert [(r["kind"], r["item"], r["value"]) for r in rows] == [("property", "home", MINIMAL)]
