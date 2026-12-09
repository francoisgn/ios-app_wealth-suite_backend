"""#9: manual assets and liabilities, written whole through the write API (#11), history from the trace."""

import pytest
from starlette.testclient import TestClient
from test_app import MTLS, settings

from powens_webhook.server import create_app
from powens_webhook.store import Store

MADE = "2026-12-09T09:00:00+00:00"
HOME = {
    "type": "asset",
    "label": "Home",
    "currency": "EUR",
    "value": 450000,
    "owner": "joint",
    "share": 50,
    "as_of": "2026-11-30",
}
LOAN = {
    "type": "liability",
    "label": "Mortgage",
    "currency": "EUR",
    "value": 210000.5,
    "owner": "joint",
    "share": 50,
    "as_of": "2026-11-30",
    "mortgage": {"rate": 1.35, "monthly_payment": 1250, "end_date": "2041-06-30"},
}


def put(eid, data, item="home-1", op="set", made_at=MADE):
    e = {"id": eid, "kind": "manual", "item": item, "field": "data", "op": op, "made_at": made_at}
    if op == "set":
        e["value"] = data
    return e


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "state.db")


def items(store):
    return {r["item"]: r["value"] for r in store.user_data(0, 1000)["rows"] if r["kind"] == "manual"}


def test_create_replace_remove(store):
    assert store.apply_edits([put("a", HOME), put("b", LOAN, item="loan-1")]) == [
        {"id": "a", "status": "applied"},
        {"id": "b", "status": "applied"},
    ]
    assert items(store) == {"home-1": HOME, "loan-1": LOAN}
    store.apply_edits([put("c", HOME | {"value": 460000, "as_of": "2026-12-08"})])
    assert items(store)["home-1"]["value"] == 460000
    store.apply_edits([put("d", None, op="clear")])
    assert items(store)["home-1"] is None


def test_history_feed_gives_every_value(store):
    store.apply_edits([put("a", HOME), put("c", HOME | {"value": 460000}), put("d", None, op="clear")])
    page = store.user_data_history(0, 1000)
    got = [(r["item"], r["value"]["value"] if r["value"] else None, r["actor"], r["made_at"]) for r in page["rows"]]
    assert got == [
        ("home-1", 450000, "iphone", MADE),
        ("home-1", 460000, "iphone", MADE),
        ("home-1", None, "iphone", MADE),
    ]
    assert page["latest"] == page["rows"][-1]["seq"] and page["more"] is False
    rest = store.user_data_history(page["rows"][0]["seq"], 1)
    assert [r["value"]["value"] for r in rest["rows"]] == [460000] and rest["more"] is True


def test_mortgage_without_optional_block_is_fine(store):
    loan = {k: v for k, v in LOAN.items() if k != "mortgage"}
    assert store.apply_edits([put("a", loan)])[0]["status"] == "applied"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"type": "car"}, "bad value"),
        ({"label": ""}, "bad value"),
        ({"label": "x" * 101}, "bad value"),
        ({"label": 7}, "bad value"),
        ({"currency": "eur"}, "bad value"),
        ({"currency": "EURO"}, "bad value"),
        ({"currency": None}, "bad value"),
        ({"value": -1}, "bad value"),
        ({"value": 10**12 + 1}, "bad value"),
        ({"value": "1000"}, "bad value"),
        ({"value": True}, "bad value"),
        ({"as_of": "2026-13-01"}, "bad value"),
        ({"as_of": "30/11/2026"}, "bad value"),
        ({"as_of": "2999-01-01"}, "bad value"),
        ({"owner": "boss"}, "bad value"),
        ({"owner": "me", "share": 50}, "share does not match owner"),
        ({"mortgage": {"rate": 1, "monthly_payment": 1, "end_date": "2041-06-30"}}, "mortgage only on a liability"),
        ({"note": "x"}, "unknown key"),
    ],
)
def test_incoherent_asset_is_refused(store, change, reason):
    res = store.apply_edits([put("bad", HOME | change), put("ok", HOME, item="other")])
    assert res == [{"id": "bad", "status": "rejected", "reason": reason}, {"id": "ok", "status": "applied"}]


@pytest.mark.parametrize("missing", ["type", "label", "currency", "value", "owner", "share", "as_of"])
def test_missing_key_is_refused(store, missing):
    data = {k: v for k, v in HOME.items() if k != missing}
    assert store.apply_edits([put("bad", data)])[0] == {"id": "bad", "status": "rejected", "reason": "missing key"}


@pytest.mark.parametrize(
    ("mortgage", "reason"),
    [
        ({"rate": 101, "monthly_payment": 1250, "end_date": "2041-06-30"}, "bad value"),
        ({"rate": -1, "monthly_payment": 1250, "end_date": "2041-06-30"}, "bad value"),
        ({"rate": 1.35, "monthly_payment": 0, "end_date": "2041-06-30"}, "bad value"),
        ({"rate": 1.35, "monthly_payment": 1250, "end_date": "2026-11-30"}, "bad value"),
        ({"rate": 1.35, "monthly_payment": 1250, "end_date": "2041-13-01"}, "bad value"),
        ({"rate": 1.35, "monthly_payment": 1250}, "missing key"),
        ({"rate": 1.35, "monthly_payment": 1250, "end_date": "2041-06-30", "x": 1}, "unknown key"),
        ("fixed", "bad value"),
    ],
)
def test_incoherent_mortgage_is_refused(store, mortgage, reason):
    res = store.apply_edits([put("bad", LOAN | {"mortgage": mortgage}, item="loan-1")])
    assert res[0] == {"id": "bad", "status": "rejected", "reason": reason}


@pytest.mark.parametrize("item", ["", "a b", "x" * 65, 7, None, ["a"]])
def test_bad_item_id_is_refused(store, item):
    assert store.apply_edits([put("bad", HOME, item=item)])[0]["reason"] == "unknown item"


def test_whole_object_only(store):
    e = put("bad", HOME) | {"field": "value"}
    assert store.apply_edits([e])[0]["reason"] == "unknown kind or field"


# --- HTTP


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(settings(tmp_path)))


def test_api_history(client):
    client.post("/api/edits", json={"edits": [put("a", HOME)]}, headers=MTLS)
    assert client.get("/api/user-data/history").status_code == 403
    body = client.get("/api/user-data/history", headers=MTLS).json()
    assert set(body) == {"rows", "next", "more", "latest"}
    assert body["rows"][0]["value"] == HOME and body["rows"][0]["kind"] == "manual"


@pytest.mark.parametrize("q", ["after=x", "after=-1", "limit=0", "limit=5001"])
def test_api_history_bad_params(client, q):
    assert client.get(f"/api/user-data/history?{q}", headers=MTLS).status_code == 400


def test_as_of_allows_the_user_time_zone_ahead_of_utc(store):
    from datetime import UTC, datetime, timedelta

    today = datetime.now(UTC).date()
    tomorrow, after = (today + timedelta(days=1)).isoformat(), (today + timedelta(days=2)).isoformat()
    assert store.apply_edits([put("a", HOME | {"as_of": tomorrow})])[0]["status"] == "applied"
    assert store.apply_edits([put("b", HOME | {"as_of": after})])[0]["reason"] == "bad value"


HUGE = 10**400


@pytest.mark.parametrize(
    "data",
    [
        HOME | {"value": HUGE},
        HOME | {"share": HUGE, "owner": "joint"},
        LOAN | {"mortgage": LOAN["mortgage"] | {"rate": HUGE}},
        LOAN | {"mortgage": LOAN["mortgage"] | {"monthly_payment": HUGE}},
        HOME | {"value": float("nan")},
        HOME | {"value": float("inf")},
        HOME | {"share": float("nan"), "owner": "joint"},
        LOAN | {"mortgage": LOAN["mortgage"] | {"rate": float("nan")}},
    ],
)
def test_huge_or_non_finite_numbers_are_refused_not_a_crash(store, data):
    res = store.apply_edits([put("ok", HOME, item="first"), put("bad", data, item="x")])
    assert res == [{"id": "ok", "status": "applied"}, {"id": "bad", "status": "rejected", "reason": "bad value"}]


def test_non_finite_is_refused_even_where_no_range_applies():
    from powens_webhook.store import _is_number

    assert not _is_number(float("nan")) and not _is_number(float("inf")) and _is_number(HUGE)


@pytest.mark.parametrize("label", [" " * 500 + "x", "​", " ​\t", "x" * 100 + " "])
def test_label_without_visible_text_or_too_long_is_refused(store, label):
    assert store.apply_edits([put("bad", HOME | {"label": label})])[0]["reason"] == "bad value"


def test_label_of_100_visible_chars_is_fine(store):
    assert store.apply_edits([put("ok", HOME | {"label": "é" * 100})])[0]["status"] == "applied"
