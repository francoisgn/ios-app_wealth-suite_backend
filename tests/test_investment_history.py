import copy
import json
import logging
import threading

import httpx
import pytest
from starlette.testclient import TestClient
from test_app import MTLS, SYNCED, settings, signed

from powens_webhook.powens import PowensClient, PowensError
from powens_webhook.server import create_app
from powens_webhook.store import Store

ETF = {
    "id": 900,
    "id_account": 12,
    "label": "ETF World",
    "code": "FR0011869353",
    "code_type": "ISIN",
    "quantity": 10.0,
    "unitprice": 400.0,
    "unitvalue": 450.0,
    "valuation": 4500.0,
    "diff": 500.0,
    "vdate": "2026-12-04",
    "deleted": None,
    "details": {"asset_category": "Actions"},
}
FUND = {
    "id": 901,
    "id_account": 12,
    "label": "Fonds euro",
    "code": None,
    "quantity": 500.0,
    "unitprice": 1.0,
    "unitvalue": 1.0,
    "valuation": 500.0,
    "vdate": "2026-12-01",
    "deleted": None,
    "details": None,
}


def synced(*investments, wid=42):
    """CONNECTION_SYNCED whose account 12 (PEA, EUR) carries the given investments."""
    p = copy.deepcopy(SYNCED)
    p["id_webhook_data"] = wid
    p["connection"]["accounts"][1]["investments"] = [copy.deepcopy(i) for i in investments]
    return p


def account_synced(*investments, wid=42):
    """ACCOUNT_SYNCED for account 12 (payload = the bank account object)."""
    acc = copy.deepcopy(SYNCED["connection"]["accounts"][1])
    acc |= {"id_webhook_data": wid, "id_connection": 3, "investments": [copy.deepcopy(i) for i in investments]}
    return acc


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "state.db")


def rows(store, after=0):
    return store.investment_history(after, 5000)["rows"]


def state(store):
    """The current positions as (id, deleted), by id."""
    return sorted((i["id"], i["deleted"]) for i in store.investments())


def brief(store):
    return [(r["id_investment"], r["valuation"], r["deleted"]) for r in rows(store)]


# --- snapshot on change only


def test_first_sync_records_each_position(store):
    store.ingest("CONNECTION_SYNCED", synced(ETF, FUND), 30)
    got = rows(store)
    assert [r["id_investment"] for r in got] == [900, 901]
    first = got[0]
    assert first.pop("seq") < got[1]["seq"]
    assert first.pop("observed_at").endswith("+00:00")
    assert first == {
        "id_investment": 900,
        "id_account": 12,
        "vdate": "2026-12-04",
        "code": "FR0011869353",
        "label": "ETF World",
        "quantity": 10.0,
        "unitprice": 400.0,
        "unitvalue": 450.0,
        "valuation": 4500.0,
        "currency": "EUR",
        "asset_category": "Actions",
        "deleted": False,
    }
    assert got[1]["asset_category"] is None and got[1]["code"] is None


def test_identical_resync_writes_nothing(store):
    store.ingest("CONNECTION_SYNCED", synced(ETF, FUND, wid=1), 30)
    store.ingest("CONNECTION_SYNCED", synced(ETF, FUND, wid=2), 30)
    assert len(rows(store)) == 2


@pytest.mark.parametrize("field", ["quantity", "unitprice", "unitvalue", "valuation"])
def test_a_tracked_value_change_appends_a_row(store, field):
    store.ingest("CONNECTION_SYNCED", synced(ETF, wid=1), 30)
    store.ingest("CONNECTION_SYNCED", synced(ETF | {field: 7.5, "vdate": "2026-12-05"}, wid=2), 30)
    got = rows(store)
    assert len(got) == 2
    assert (got[1][field], got[1]["vdate"]) == (7.5, "2026-12-05")
    assert got[0][field] == ETF[field]


def test_a_value_going_to_null_or_back_appends_a_row(store):
    store.ingest("CONNECTION_SYNCED", synced(ETF, wid=1), 30)
    store.ingest("CONNECTION_SYNCED", synced(ETF | {"unitprice": None}, wid=2), 30)
    store.ingest("CONNECTION_SYNCED", synced(ETF, wid=3), 30)
    assert [r["unitprice"] for r in rows(store)] == [400.0, None, 400.0]


@pytest.mark.parametrize("change", [{"label": "Renamed"}, {"vdate": "2026-12-05"}, {"diff": 1.0}])
def test_an_untracked_change_alone_writes_nothing(store, change):
    store.ingest("CONNECTION_SYNCED", synced(ETF, wid=1), 30)
    store.ingest("CONNECTION_SYNCED", synced(ETF | change, wid=2), 30)
    assert len(rows(store)) == 1


def test_powens_deleted_date_appends_a_deleted_row_once(store):
    store.ingest("CONNECTION_SYNCED", synced(ETF, wid=1), 30)
    store.ingest("CONNECTION_SYNCED", synced(ETF | {"deleted": "2026-12-06 08:00:00"}, wid=2), 30)
    store.ingest("CONNECTION_SYNCED", synced(ETF | {"deleted": "2026-12-06 08:00:00"}, wid=3), 30)
    assert brief(store) == [(900, 4500.0, False), (900, 4500.0, True)]


def test_account_synced_records_too(store):
    store.ingest("ACCOUNT_SYNCED", account_synced(ETF), 30)
    assert brief(store) == [(900, 4500.0, False)]
    assert rows(store)[0]["currency"] == "EUR"


@pytest.mark.parametrize("build", [synced, account_synced], ids=["CONNECTION_SYNCED", "ACCOUNT_SYNCED"])
def test_a_webhook_list_without_a_known_position_deletes_nothing(store, build):
    # both webhooks document `investments` as "the new investments that were found": absence proves nothing
    event = "CONNECTION_SYNCED" if build is synced else "ACCOUNT_SYNCED"
    store.ingest("CONNECTION_SYNCED", synced(ETF, FUND, wid=1), 30)
    store.ingest(event, build(FUND | {"valuation": 510.0}, wid=2), 30)
    store.ingest(event, build(wid=3), 30)
    assert brief(store) == [(900, 4500.0, False), (901, 500.0, False), (901, 510.0, False)]
    assert sorted(i["id"] for i in store.investments()) == [900, 901]


def test_account_disabled_appends_deleted_rows_once(store):
    store.ingest("CONNECTION_SYNCED", synced(ETF, FUND, wid=1), 30)
    store.ingest("ACCOUNT_DISABLED", {"id_webhook_data": 2, "id": 12}, 30)
    store.ingest("ACCOUNT_DISABLED", {"id_webhook_data": 3, "id": 12}, 30)
    assert brief(store)[2:] == [(900, 4500.0, True), (901, 500.0, True)]
    # operator decision 2026-12-08: a position that left stays in the current state, flagged, never live
    assert state(store) == [(900, True), (901, True)]
    assert store.counts()["investment_history_live_positions"] == 0


def test_connection_deleted_keeps_history_and_a_reappearing_position_continues_it(store):
    store.ingest("CONNECTION_SYNCED", synced(ETF, wid=1), 30)
    store.ingest("CONNECTION_DELETED", {"id_webhook_data": 2, "connection": {"id": 3}}, 30)
    assert state(store) == [(900, True)]
    store.ingest("CONNECTION_SYNCED", synced(ETF, wid=3), 30)
    assert brief(store) == [(900, 4500.0, False), (900, 4500.0, True), (900, 4500.0, False)]
    assert rows(store)[1]["currency"] == "EUR"
    assert state(store) == [(900, False)] and store.investments()[0]["deleted_at"] is None


# --- full list from the API (GET .../investments): absence means gone


def test_replace_marks_absent_positions_deleted_and_keeps_them_flagged_in_the_state(store):
    store.ingest("CONNECTION_SYNCED", synced(ETF, FUND, wid=1), 30)
    store.replace_investments([ETF | {"valuation": 4600.0}], account=12)
    assert brief(store)[2:] == [(900, 4600.0, False), (901, 500.0, True)]
    assert state(store) == [(900, False), (901, True)]
    gone = next(i for i in store.investments() if i["id"] == 901)
    assert gone["deleted_at"] == rows(store)[-1]["observed_at"] and gone["valuation"] == 500.0
    store.replace_investments([ETF | {"valuation": 4600.0}], account=12)
    assert len(rows(store)) == 4 and state(store) == [(900, False), (901, True)]
    store.replace_investments([ETF | {"valuation": 4600.0}, FUND], account=12)  # it comes back
    assert state(store) == [(900, False), (901, False)] and brief(store)[-1] == (901, 500.0, False)


def test_replace_by_connection_covers_its_enabled_accounts_only(store):
    p = synced(ETF, wid=1)
    p["connection"]["accounts"][0]["investments"] = [FUND | {"id_account": 11}]
    store.ingest("CONNECTION_SYNCED", p, 30)
    other = {"id": 4, "accounts": [{"id": 40, "currency": "EUR", "investments": [ETF | {"id": 950, "id_account": 40}]}]}
    store.ingest("CONNECTION_SYNCED", {"id_webhook_data": 2, "connection": other}, 30)
    store.replace_investments([], connection=3)
    assert brief(store)[3:] == [(901, 500.0, True), (900, 4500.0, True)]
    assert state(store) == [(900, True), (901, True), (950, False)]


def test_replace_ignores_positions_of_accounts_outside_its_scope(store):
    store.ingest("CONNECTION_SYNCED", synced(ETF, wid=1), 30)
    store.replace_investments([ETF, FUND | {"id_account": 77}], connection=3)  # 77: an account we do not hold
    assert brief(store) == [(900, 4500.0, False)]
    store.ingest("ACCOUNT_DISABLED", {"id_webhook_data": 2, "id": 12}, 30)
    store.replace_investments([ETF], account=12)  # a late answer for an account disabled meanwhile
    assert brief(store) == [(900, 4500.0, False), (900, 4500.0, True)]


# --- migration


def test_seed_at_startup_for_positions_without_history(tmp_path):
    path = tmp_path / "state.db"
    s = Store(path)
    s.ingest("CONNECTION_SYNCED", synced(ETF, FUND), 30)
    with s._conn() as db:  # state written by a version without investment history
        db.execute("DROP TABLE investment_history")
        db.execute("DROP TABLE investment_unitvalues")
        db.execute("DROP TABLE investment_backfill")
    s2 = Store(path)
    got = rows(s2)
    assert [(r["id_investment"], r["valuation"], r["currency"], r["unitprice"]) for r in got] == [
        (900, 4500.0, "EUR", 400.0),
        (901, 500.0, "EUR", 1.0),
    ]
    assert got[0]["asset_category"] == "Actions" and got[0]["vdate"] == "2026-12-04"
    Store(path)
    assert len(rows(s2)) == 2


# --- cursor


def test_cursor_paging_and_latest(store):
    assert store.investment_history(0, 10) == {"rows": [], "next": 0, "more": False, "latest": 0}
    for i, val in enumerate([1.0, 2.0, 3.0, 4.0]):
        store.ingest("CONNECTION_SYNCED", synced(ETF | {"valuation": val}, wid=i), 30)
    page = store.investment_history(0, 3)
    assert len(page["rows"]) == 3 and page["more"] is True and page["latest"] == 4
    assert page["next"] == page["rows"][-1]["seq"]
    rest = store.investment_history(page["next"], 3)
    assert [r["valuation"] for r in rest["rows"]] == [4.0] and rest["more"] is False
    full = store.investment_history(0, 4)  # exactly a full page: nothing more
    assert len(full["rows"]) == 4 and full["more"] is False
    assert store.investment_history(rest["next"], 3) == {"rows": [], "next": 4, "more": False, "latest": 4}
    restored = store.investment_history(999, 3)
    assert restored["rows"] == [] and restored["latest"] == 4


def test_seq_is_never_reused(store):
    store.ingest("CONNECTION_SYNCED", synced(ETF, FUND, wid=1), 30)
    with store._conn() as db:
        db.execute("DELETE FROM investment_history WHERE seq = 2")
    store.ingest("CONNECTION_SYNCED", synced(ETF | {"valuation": 1.0}, FUND, wid=2), 30)
    assert [r["seq"] for r in rows(store)] == [1, 3, 4]


# --- API


def post(client, event, payload):
    path = f"/webhook/{event}"
    body = json.dumps(payload).encode()
    return client.post(path, content=body, headers=signed(path, body))


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(settings(tmp_path)))


def test_api_requires_mtls(client):
    assert client.get("/api/investments/history").status_code == 403
    assert client.get("/api/investments/900/unitvalues").status_code == 403


def test_api_returns_rows_after_cursor(client):
    assert post(client, "CONNECTION_SYNCED", synced(ETF, FUND)).status_code == 200
    body = client.get("/api/investments/history", headers=MTLS).json()
    assert [x["id_investment"] for x in body["rows"]] == [900, 901]
    assert (body["more"], body["latest"], body["next"]) == (False, 2, 2)
    again = client.get(f"/api/investments/history?after={body['next']}", headers=MTLS).json()
    assert again["rows"] == [] and again["next"] == body["next"]


def test_api_limit_bounds_and_default(client, monkeypatch):
    seen = []
    real = Store.investment_history
    monkeypatch.setattr(Store, "investment_history", lambda self, a, n: seen.append(n) or real(self, a, n))
    for q in ("", "?limit=1", "?limit=5000"):
        assert client.get(f"/api/investments/history{q}", headers=MTLS).status_code == 200
    assert seen == [1000, 1, 5000]


@pytest.mark.parametrize(
    "q", ["after=x", "after=-1", "after=%2B1", "after=1_0", "after=9223372036854775808", "limit=0", "limit=5001"]
)
def test_api_bad_params(client, q):
    assert client.get(f"/api/investments/history?{q}", headers=MTLS).status_code == 400


def test_api_exposes_the_new_fields(client):
    p = synced(ETF, FUND | {"deleted": "2026-12-06 08:00:00"})
    p["connection"]["accounts"][0]["transactions"] = [
        {"id": 100, "date": "2026-12-01", "value": -12.3, "wording": "BOULANGERIE", "type": "card"},
        {"id": 101, "date": "2026-12-02", "value": 5.0, "wording": "COUPON", "type": "a_type_added_later"},
        {"id": 102, "date": "2026-12-03", "value": 1.0, "wording": "NO TYPE"},
    ]
    post(client, "CONNECTION_SYNCED", p)
    tx = client.get("/api/transactions", headers=MTLS).json()["transactions"]
    assert [(t["id"], t["type"]) for t in tx] == [(102, None), (101, "a_type_added_later"), (100, "card")]
    assert tx[2] == {"id": 100, "id_account": 11, "date": "2026-12-01", "value": -12.3, "wording": "BOULANGERIE"} | {
        "type": "card"
    }
    inv = client.get("/api/investments", headers=MTLS).json()["investments"]
    seen = client.get("/api/investments/history", headers=MTLS).json()
    assert inv == [
        {
            "id": 900,
            "id_account": 12,
            "label": "ETF World",
            "code": "FR0011869353",
            "quantity": 10.0,
            "unitvalue": 450.0,
            "valuation": 4500.0,
            "diff": 500.0,
            "asset_category": "Actions",
            "unitprice": 400.0,
            "vdate": "2026-12-04",
            "deleted": False,
            "deleted_at": None,
        },
        {
            "id": 901,
            "id_account": 12,
            "label": "Fonds euro",
            "code": None,
            "quantity": 500.0,
            "unitvalue": 1.0,
            "valuation": 500.0,
            "diff": None,
            "asset_category": None,
            "unitprice": 1.0,
            "vdate": "2026-12-01",
            "deleted": True,
            "deleted_at": seen["rows"][1]["observed_at"],
        },
    ]


def test_api_serves_positions_stored_before_the_new_fields(tmp_path):
    s = Store(tmp_path / "powens.sqlite3")
    with s._conn() as db:  # rows as the previous version wrote them: minimal raw objects
        db.execute("INSERT INTO investments (id, id_account, label, valuation, raw) VALUES (1, 12, 'Old', 9.0, '{}')")
        db.execute("INSERT INTO transactions (id, id_account, date, value, raw) VALUES (1, 11, '2026-01-01', 1, '{}')")
    c = TestClient(create_app(settings(tmp_path)))
    inv = c.get("/api/investments", headers=MTLS).json()["investments"][0]
    assert (inv["asset_category"], inv["unitprice"], inv["vdate"], inv["deleted"]) == (None, None, None, False)
    assert inv["deleted_at"] is None
    assert c.get("/api/transactions", headers=MTLS).json()["transactions"][0]["type"] is None
    assert [r["id_investment"] for r in c.get("/api/investments/history", headers=MTLS).json()["rows"]] == [1]


# --- after a sync webhook: full list from the API, then the unit-value backfill


class Powens:
    """Offline Powens: answers the two investment routes, counts calls, can be told to fail."""

    def __init__(self, tmp_path, portfolio):
        self.portfolio = portfolio
        self.calls = []
        self.fail = set()
        self.extra = {}
        self.values = {
            900: [
                {"id": 2, "id_investment": 900, "vdate": "2026-12-03", "unitvalue": 449.0},
                {"id": 1, "id_investment": 900, "vdate": "2026-12-02", "unitvalue": 440.0, "original_unitvalue": None},
            ]
        }
        self.settings = settings(tmp_path)
        self.settings.user_file.write_text(json.dumps({"id_user": 7, "auth_token": "usertoken"}))
        self.client = PowensClient(self.settings, transport=httpx.MockTransport(self.handle))
        self.app = TestClient(create_app(self.settings, self.client))

    def handle(self, request):
        path = request.url.path.removeprefix("/2.0/users/me/")
        self.calls.append(path)
        assert request.headers["authorization"] == "Bearer usertoken"
        if path in self.fail:
            return httpx.Response(500, json={"code": "internalServerError", "description": "LEAK ETF World 4500"})
        assert request.url.params["limit"] == "1000"  # the documented maximum, asked explicitly
        if path.endswith("/history"):
            inv_id = int(path.split("/")[1])
            return httpx.Response(200, json={"investmentvalues": self.values.get(inv_id, [])} | self.extra)
        return httpx.Response(200, json={"investments": self.portfolio} | self.extra)

    def history(self):
        return self.app.get("/api/investments/history", headers=MTLS).json()["rows"]

    def unitvalues(self, inv_id):
        return self.app.get(f"/api/investments/{inv_id}/unitvalues", headers=MTLS).json()


@pytest.fixture
def powens(tmp_path):
    return Powens(tmp_path, [ETF, FUND])


def test_connection_synced_refreshes_from_the_api_and_backfills_once(powens):
    assert post(powens.app, "CONNECTION_SYNCED", synced(ETF, FUND, wid=1)).status_code == 200
    assert powens.calls == ["connections/3/investments", "investments/900/history", "investments/901/history"]
    assert powens.unitvalues(900) == {
        "id_investment": 900,
        "backfilled": True,
        "unitvalues": [{"vdate": "2026-12-02", "unitvalue": 440.0}, {"vdate": "2026-12-03", "unitvalue": 449.0}],
    }
    assert powens.unitvalues(901) == {"id_investment": 901, "backfilled": True, "unitvalues": []}
    powens.calls.clear()
    powens.values[900].append({"vdate": "2026-12-04", "unitvalue": 450.0})
    post(powens.app, "CONNECTION_SYNCED", synced(ETF, FUND, wid=2))
    assert powens.calls == ["connections/3/investments"]
    assert len(powens.unitvalues(900)["unitvalues"]) == 2


def test_a_position_missing_from_the_api_list_is_marked_deleted(powens):
    # scope point 4: the webhook may list only new positions, the API list is the account's portfolio
    post(powens.app, "CONNECTION_SYNCED", synced(ETF, FUND, wid=1))
    powens.portfolio = [ETF | {"valuation": 4700.0}]
    assert post(powens.app, "ACCOUNT_SYNCED", account_synced(wid=2)).status_code == 200
    assert "accounts/12/investments" in powens.calls
    assert [(r["id_investment"], r["valuation"], r["deleted"]) for r in powens.history()[2:]] == [
        (900, 4700.0, False),
        (901, 500.0, True),
    ]
    inv = powens.app.get("/api/investments", headers=MTLS).json()["investments"]
    assert [(i["id"], i["valuation"], i["deleted"]) for i in inv] == [(900, 4700.0, False), (901, 500.0, True)]
    assert inv[1]["deleted_at"] == powens.history()[-1]["observed_at"]


def test_a_position_only_known_from_the_api_list_is_recorded_and_backfilled(powens):
    post(powens.app, "CONNECTION_SYNCED", synced(wid=1))
    assert [r["id_investment"] for r in powens.history()] == [900, 901]
    assert powens.unitvalues(900)["backfilled"] is True


def test_a_duplicate_delivery_calls_nothing(powens):
    post(powens.app, "CONNECTION_SYNCED", synced(ETF, wid=1))
    powens.calls.clear()
    assert post(powens.app, "CONNECTION_SYNCED", synced(ETF, wid=1)).status_code == 200
    assert powens.calls == []


def test_other_events_call_nothing(powens):
    post(powens.app, "CONNECTION_SYNCED", synced(ETF, wid=1))
    powens.calls.clear()
    post(powens.app, "ACCOUNT_DISABLED", {"id_webhook_data": 2, "id": 12})
    post(powens.app, "USER_DELETED", {"id_webhook_data": 3, "id": 7})
    assert powens.calls == []


def test_a_failed_backfill_keeps_the_state_and_is_retried_on_the_next_sync(powens, caplog):
    powens.fail = {"investments/900/history"}
    with caplog.at_level(logging.INFO, logger="powens_webhook"):
        assert post(powens.app, "CONNECTION_SYNCED", synced(ETF, FUND, wid=1)).status_code == 200
    assert [r["id_investment"] for r in powens.history()] == [900, 901]
    assert powens.unitvalues(900) == {"id_investment": 900, "backfilled": False, "unitvalues": []}
    assert powens.unitvalues(901)["backfilled"] is True  # one failure does not block the other positions
    assert "investments/900/history: 500" in caplog.text
    assert "LEAK" not in caplog.text and "usertoken" not in caplog.text
    powens.fail = set()
    powens.calls.clear()
    post(powens.app, "CONNECTION_SYNCED", synced(ETF, FUND, wid=2))
    assert powens.calls == ["connections/3/investments", "investments/900/history"]
    assert len(powens.unitvalues(900)["unitvalues"]) == 2


def test_a_failed_refresh_keeps_the_webhook_state_and_still_backfills(powens, caplog):
    powens.fail = {"connections/3/investments"}
    powens.portfolio = []
    with caplog.at_level(logging.INFO, logger="powens_webhook"):
        assert post(powens.app, "CONNECTION_SYNCED", synced(ETF, wid=1)).status_code == 200
    assert [(r["id_investment"], r["deleted"]) for r in powens.history()] == [(900, False)]
    assert powens.unitvalues(900)["backfilled"] is True
    assert "connections/3/investments: 500" in caplog.text and "LEAK" not in caplog.text


@pytest.mark.parametrize(
    "answer",
    [
        {"investments": None},
        {"unexpected": 1},
        [1],
        {"investments": [{"no": "id"}]},
        {"investments": [ETF | {"id": True}]},  # a JSON true is not an id (Python: True == 1)
        {"investments": [ETF | {"id": "900"}]},
        {"investments": [ETF, "not an object"]},
    ],
)
def test_an_unreadable_list_is_a_failure_not_an_empty_portfolio(powens, answer):
    post(powens.app, "CONNECTION_SYNCED", synced(ETF, FUND, wid=1))
    powens.portfolio = None
    powens.client.http = httpx.Client(
        base_url=powens.settings.api_base, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=answer))
    )
    assert post(powens.app, "CONNECTION_SYNCED", synced(ETF, FUND, wid=2)).status_code == 200
    assert [r["deleted"] for r in powens.history()] == [False, False]


def test_a_network_error_is_a_failure_too(powens):
    def down(request):
        raise httpx.ConnectError("no route")

    powens.client.http = httpx.Client(base_url=powens.settings.api_base, transport=httpx.MockTransport(down))
    assert post(powens.app, "CONNECTION_SYNCED", synced(ETF, wid=1)).status_code == 200
    assert powens.unitvalues(900)["backfilled"] is False
    with pytest.raises(PowensError, match="ConnectError"):
        powens.client.investment_unitvalues(900)


def test_without_a_powens_user_the_webhook_still_stores(client):
    assert post(client, "CONNECTION_SYNCED", synced(ETF)).status_code == 200
    body = client.get("/api/investments/900/unitvalues", headers=MTLS).json()
    assert body == {"id_investment": 900, "backfilled": False, "unitvalues": []}


def test_backfill_gives_up_after_three_failures_in_one_pass(powens):
    many = [ETF | {"id": 900 + i} for i in range(5)]
    powens.portfolio = many
    powens.fail = {f"investments/{900 + i}/history" for i in range(5)}
    post(powens.app, "CONNECTION_SYNCED", synced(*many, wid=1))
    assert powens.calls == ["connections/3/investments"] + [f"investments/{900 + i}/history" for i in range(3)]


def test_deleted_positions_are_not_backfilled(powens):
    powens.portfolio = [ETF | {"deleted": "2026-12-06 08:00:00"}]
    post(powens.app, "CONNECTION_SYNCED", synced(wid=1))
    assert powens.calls == ["connections/3/investments"]


def test_saving_unit_values_twice_is_idempotent(store):
    values = [{"vdate": "2026-12-02", "unitvalue": 440.0}, {"vdate": None, "unitvalue": 1.0}, {"unitvalue": 2.0}]
    store.ingest("CONNECTION_SYNCED", synced(ETF), 30)
    assert store.pending_unitvalues() == [900]
    store.save_unitvalues(900, values)
    store.save_unitvalues(900, [{"vdate": "2026-12-02", "unitvalue": 441.0}])
    assert store.unitvalues(900)["unitvalues"] == [{"vdate": "2026-12-02", "unitvalue": 441.0}]
    assert store.pending_unitvalues() == []
    store.unitvalues_attempted(900)  # a late attempt mark does not undo a finished backfill
    assert store.pending_unitvalues() == [] and store.unitvalues(900)["backfilled"] is True


@pytest.mark.parametrize("inv_id", ["x", "-1", "1.5", "9223372036854775808"])
def test_unitvalues_of_a_malformed_id_is_404(client, inv_id):
    assert client.get(f"/api/investments/{inv_id}/unitvalues", headers=MTLS).status_code == 404


def test_counts_for_the_status_command(store):
    store.ingest("CONNECTION_SYNCED", synced(ETF, FUND, wid=1), 30)
    store.ingest("CONNECTION_SYNCED", synced(ETF | {"valuation": 1.0}, FUND, wid=2), 30)
    store.replace_investments([ETF], account=12)
    store.ingest("ACCOUNT_SYNCED", account_synced(ETF | {"id": 902, "deleted": "2026-12-06 08:00:00"}, wid=3), 30)
    assert store.counts() == {
        "investments": 3,
        "investment_history_rows": 6,
        "investment_history_positions": 3,
        "investment_history_live_positions": 1,
        "unitvalues_backfilled": 0,
    }


def test_status_prints_counts_only(tmp_path, monkeypatch, capsys):
    from powens_webhook.__main__ import main

    Store(tmp_path / "powens.sqlite3").ingest("CONNECTION_SYNCED", synced(ETF, FUND), 30)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["counts"]["investment_history_live_positions"] == 2
    assert "ETF World" not in out and "FR0011869353" not in out


# --- review round 1


def test_a_failing_backfill_does_not_starve_the_other_positions(powens):
    many = [ETF | {"id": 900 + i} for i in range(5)]
    powens.portfolio = many
    powens.fail = {f"investments/{i}/history" for i in (900, 901, 902)}
    pulls = []
    for wid in (1, 2, 3):
        powens.calls.clear()
        post(powens.app, "CONNECTION_SYNCED", synced(*many, wid=wid))
        pulls.append([int(c.split("/")[1]) for c in powens.calls if c.endswith("/history")])
    # never tried first, then the oldest attempt; a pass still stops after three failures
    assert pulls == [[900, 901, 902], [903, 904, 900, 901, 902], [900, 901, 902]]
    assert [powens.unitvalues(i)["backfilled"] for i in range(900, 905)] == [False, False, False, True, True]


def test_the_oldest_attempt_is_retried_first(store):
    store.ingest("CONNECTION_SYNCED", synced(ETF, FUND, ETF | {"id": 902}), 30)
    assert store.pending_unitvalues() == [900, 901, 902]
    store.unitvalues_attempted(900)
    assert store.pending_unitvalues() == [901, 902, 900]
    store.unitvalues_attempted(902)
    store.unitvalues_attempted(900)
    assert store.pending_unitvalues() == [901, 902, 900]
    assert store.counts()["unitvalues_backfilled"] == 0 and store.unitvalues(900)["backfilled"] is False


NEXT = {"next": {"href": "https://demo-sandbox.biapi.pro/2.0/users/me/investments?offset=1"}}


@pytest.mark.parametrize("extra", [{"_links": NEXT}, {"_link": NEXT}], ids=["_links", "_link"])
def test_a_paged_list_is_not_the_whole_portfolio(powens, caplog, extra):
    # Powens lists are paginated (API design, "Lists pagination"): a page with a next link proves no absence
    post(powens.app, "CONNECTION_SYNCED", synced(ETF, FUND, wid=1))
    powens.portfolio = [ETF]
    powens.extra = extra
    with caplog.at_level(logging.INFO, logger="powens_webhook"):
        assert post(powens.app, "CONNECTION_SYNCED", synced(ETF, wid=2)).status_code == 200
        assert post(powens.app, "ACCOUNT_SYNCED", account_synced(ETF, wid=3)).status_code == 200
    assert [(r["id_investment"], r["deleted"]) for r in powens.history()] == [(900, False), (901, False)]
    assert "connections/3/investments: more than one page" in caplog.text
    assert "accounts/12/investments: more than one page" in caplog.text


def test_a_full_page_is_not_the_whole_portfolio(powens):
    post(powens.app, "CONNECTION_SYNCED", synced(ETF, FUND, wid=1))
    powens.portfolio = [ETF | {"id": 2000 + i} for i in range(1000)]
    post(powens.app, "CONNECTION_SYNCED", synced(ETF, wid=2))
    assert [(r["id_investment"], r["deleted"]) for r in powens.history()] == [(900, False), (901, False)]


def test_a_last_page_is_the_whole_portfolio(powens):
    post(powens.app, "CONNECTION_SYNCED", synced(ETF, FUND, wid=1))
    powens.portfolio = [ETF]
    powens.extra = {"_links": {"self": {"href": "https://demo-sandbox.biapi.pro/x"}, "prev": None, "next": None}}
    post(powens.app, "CONNECTION_SYNCED", synced(ETF, wid=2))
    assert [(r["id_investment"], r["deleted"]) for r in powens.history()][2:] == [(901, True)]


def test_a_paged_unit_value_history_is_not_marked_backfilled(powens):
    powens.extra = {"_links": NEXT}
    powens.portfolio = None  # the list fails too (unexpected shape): only the history route matters here
    post(powens.app, "CONNECTION_SYNCED", synced(ETF, wid=1))
    assert powens.unitvalues(900) == {"id_investment": 900, "backfilled": False, "unitvalues": []}
    with pytest.raises(PowensError, match="more than one page"):
        powens.client.investment_unitvalues(900)


def test_an_account_list_item_without_id_account_belongs_to_that_account(powens):
    post(powens.app, "CONNECTION_SYNCED", synced(ETF, FUND, wid=1))
    bare = {k: v for k, v in ETF.items() if k != "id_account"} | {"valuation": 4700.0}
    powens.portfolio = [bare]
    assert post(powens.app, "ACCOUNT_SYNCED", account_synced(wid=2)).status_code == 200
    got = [(r["id_investment"], r["id_account"], r["valuation"], r["deleted"]) for r in powens.history()[2:]]
    assert got == [(900, 12, 4700.0, False), (901, 12, 500.0, True)]


@pytest.mark.parametrize("id_account", [None, "12", 12.0, True], ids=repr)
def test_a_connection_list_item_without_a_usable_id_account_refuses_the_list(powens, caplog, id_account):
    post(powens.app, "CONNECTION_SYNCED", synced(ETF, FUND, wid=1))
    bad = {k: v for k, v in FUND.items() if k != "id_account"} | (
        {} if id_account is None else {"id_account": id_account}
    )
    powens.portfolio = [ETF | {"valuation": 4700.0}, bad]
    with caplog.at_level(logging.INFO, logger="powens_webhook"):
        assert post(powens.app, "CONNECTION_SYNCED", synced(ETF, FUND, wid=2)).status_code == 200
    # nothing of the list is applied, not even its readable items
    assert [(r["id_investment"], r["valuation"], r["deleted"]) for r in powens.history()] == [
        (900, 4500.0, False),
        (901, 500.0, False),
    ]
    assert "investments refresh after CONNECTION_SYNCED failed" in caplog.text and "Fonds euro" not in caplog.text


def test_an_account_list_item_of_another_account_refuses_the_list(powens):
    post(powens.app, "CONNECTION_SYNCED", synced(ETF, FUND, wid=1))
    powens.portfolio = [ETF, FUND | {"id_account": 11}]
    post(powens.app, "ACCOUNT_SYNCED", account_synced(wid=2))
    assert [(r["id_investment"], r["deleted"]) for r in powens.history()] == [(900, False), (901, False)]


def test_a_position_already_deleted_gets_no_second_deleted_row(store):
    gone = ETF | {"deleted": "2026-12-06 08:00:00"}
    store.ingest("CONNECTION_SYNCED", synced(ETF, FUND, wid=1), 30)
    store.ingest("CONNECTION_SYNCED", synced(gone, FUND | {"deleted": "2026-12-06 08:00:00"}, wid=2), 30)
    assert len(rows(store)) == 4
    store.replace_investments([FUND | {"deleted": "2026-12-06 08:00:00"}], account=12)  # 900 leaves the list
    assert len(rows(store)) == 4
    store.ingest("ACCOUNT_DISABLED", {"id_webhook_data": 3, "id": 12}, 30)  # 901 still stored, flagged
    assert len(rows(store)) == 4
    store.ingest("CONNECTION_SYNCED", synced(gone, wid=4), 30)
    store.ingest("CONNECTION_DELETED", {"id_webhook_data": 5, "connection": {"id": 3}}, 30)
    assert len(rows(store)) == 4


@pytest.mark.parametrize("field", ["quantity", "unitprice", "unitvalue", "valuation"])
def test_a_decimal_sent_as_text_is_the_same_value(store, field):
    # Powens types these as Decimal; whatever the JSON form, an unchanged value writes nothing
    store.ingest("CONNECTION_SYNCED", synced(ETF, wid=1), 30)
    store.ingest("CONNECTION_SYNCED", synced(ETF | {field: f"{ETF[field]:.2f}"}, wid=2), 30)
    assert len(rows(store)) == 1
    store.ingest("CONNECTION_SYNCED", synced(ETF | {field: "7.50"}, wid=3), 30)
    assert rows(store)[-1][field] == 7.5 and len(rows(store)) == 2


def test_follow_ups_run_one_at_a_time(powens):
    # an API answer read during one follow-up must be applied before the next follow-up reads its own
    entered, release, overlap = threading.Event(), threading.Event(), threading.Event()
    real = powens.handle

    def slow_first(request):
        if not entered.is_set():
            entered.set()
            assert release.wait(10), "the test never released the first follow-up"
        elif not release.is_set():
            overlap.set()  # a second follow-up reached Powens while the first one was still inside
        return real(request)

    powens.client.http = httpx.Client(base_url=powens.settings.api_base, transport=httpx.MockTransport(slow_first))
    other = TestClient(powens.app.app)
    first = threading.Thread(target=post, args=(powens.app, "CONNECTION_SYNCED", synced(ETF, wid=1)))
    second = threading.Thread(target=post, args=(other, "ACCOUNT_SYNCED", account_synced(ETF, wid=2)))
    first.start()
    try:
        assert entered.wait(10), "the first follow-up never called Powens"
        second.start()
        assert not overlap.wait(1), "two follow-ups ran at the same time"
    finally:
        release.set()
        first.join(10)
        if second.ident is not None:
            second.join(10)
    assert not first.is_alive() and not second.is_alive()
    assert powens.calls[:2] == ["connections/3/investments", "investments/900/history"]
    assert "accounts/12/investments" in powens.calls[2:]


# --- review round 2


def test_a_powens_dated_position_is_served_deleted_with_the_time_it_was_seen(store):
    store.ingest("CONNECTION_SYNCED", synced(ETF, wid=1), 30)
    assert store.investments()[0]["deleted_at"] is None
    store.ingest("CONNECTION_SYNCED", synced(ETF | {"deleted": "2026-12-06 08:00:00"}, wid=2), 30)
    inv = store.investments()[0]
    assert (inv["deleted"], inv["deleted_at"]) == (True, rows(store)[-1]["observed_at"])
    assert inv["deleted_at"].endswith("+00:00")


def test_a_deleted_position_keeps_its_first_deletion_time(store):
    store.ingest("CONNECTION_SYNCED", synced(ETF, wid=1), 30)
    store.ingest("ACCOUNT_DISABLED", {"id_webhook_data": 2, "id": 12}, 30)
    first = store.investments()[0]["deleted_at"]
    store.ingest("CONNECTION_DELETED", {"id_webhook_data": 3, "connection": {"id": 3}}, 30)
    store.replace_investments([], connection=3)
    assert store.investments()[0]["deleted_at"] == first and len(rows(store)) == 2


def test_a_backfill_table_from_an_unreleased_shape_is_rebuilt_at_startup(tmp_path):
    path = tmp_path / "state.db"
    s = Store(path)
    s.ingest("CONNECTION_SYNCED", synced(ETF, FUND), 30)
    with s._conn() as db:  # the table as commit 56cddb7 of this branch created it
        db.execute("DROP TABLE investment_backfill")
        db.execute("CREATE TABLE investment_backfill (id_investment INTEGER PRIMARY KEY, done_at TEXT NOT NULL)")
        db.execute("INSERT INTO investment_backfill VALUES (900, '2026-12-08T00:00:00+00:00')")
    s2 = Store(path)
    assert s2.pending_unitvalues() == [900, 901]  # markers dropped: pulled again, which is idempotent
    s2.unitvalues_attempted(900)
    s2.save_unitvalues(901, [])
    assert s2.pending_unitvalues() == [900]
    Store(path)  # the current shape is left alone
    assert s2.unitvalues(901)["backfilled"] is True and s2.pending_unitvalues() == [900]


@pytest.mark.parametrize("bad_id", [True, "900", 900.0, None], ids=repr)
@pytest.mark.parametrize("build", [synced, account_synced], ids=["CONNECTION_SYNCED", "ACCOUNT_SYNCED"])
def test_a_webhook_item_without_an_integer_id_is_skipped(client, build, bad_id):
    # a JSON true would be stored as id 1; the webhook is still accepted, its readable items applied
    event = "CONNECTION_SYNCED" if build is synced else "ACCOUNT_SYNCED"
    assert post(client, event, build(ETF | {"id": bad_id}, FUND)).status_code == 200
    body = client.get("/api/investments/history", headers=MTLS).json()
    assert [r["id_investment"] for r in body["rows"]] == [901]
    assert [i["id"] for i in client.get("/api/investments", headers=MTLS).json()["investments"]] == [901]


def test_replace_refuses_an_item_without_an_integer_id(store):
    from powens_webhook.store import UnusableList

    store.ingest("CONNECTION_SYNCED", synced(ETF, FUND, wid=1), 30)
    with pytest.raises(UnusableList):
        store.replace_investments([ETF | {"valuation": 1.0}, FUND | {"id": True}], account=12)
    assert brief(store) == [(900, 4500.0, False), (901, 500.0, False)]


def test_deleted_at_is_when_the_position_left_not_its_last_change(store):
    dated = ETF | {"deleted": "2026-12-06 08:00:00"}
    store.ingest("CONNECTION_SYNCED", synced(ETF, wid=1), 30)
    store.ingest("CONNECTION_SYNCED", synced(dated, wid=2), 30)
    store.ingest("CONNECTION_SYNCED", synced(dated | {"valuation": 4400.0}, wid=3), 30)  # still deleted, new value
    got = rows(store)
    assert [(r["valuation"], r["deleted"]) for r in got] == [(4500.0, False), (4500.0, True), (4400.0, True)]
    assert store.investments()[0]["deleted_at"] == got[1]["observed_at"]
    store.ingest("CONNECTION_SYNCED", synced(ETF, wid=4), 30)
    store.ingest("CONNECTION_SYNCED", synced(dated, wid=5), 30)  # it left a second time: the later time
    assert store.investments()[0]["deleted_at"] == rows(store)[-1]["observed_at"] != got[1]["observed_at"]


@pytest.mark.parametrize("build", [synced, account_synced], ids=["CONNECTION_SYNCED", "ACCOUNT_SYNCED"])
def test_positions_sent_for_a_disabled_account_are_not_live(store, build):
    # Powens: disabling an account deletes its investments; a payload that still lists them changes nothing
    event = "CONNECTION_SYNCED" if build is synced else "ACCOUNT_SYNCED"
    store.ingest("CONNECTION_SYNCED", synced(ETF, wid=1), 30)
    store.ingest("ACCOUNT_DISABLED", {"id_webhook_data": 2, "id": 12}, 30)
    p = build(ETF | {"valuation": 4600.0}, FUND, wid=3)
    (p["connection"]["accounts"][1] if build is synced else p)["disabled"] = "2026-12-06 08:00:00"
    store.ingest(event, p, 30)
    assert state(store) == [(900, True)] and brief(store) == [(900, 4500.0, False), (900, 4500.0, True)]


def test_an_account_disabled_by_a_sync_payload_flags_its_positions(store):
    store.ingest("CONNECTION_SYNCED", synced(ETF, wid=1), 30)
    p = synced(ETF, wid=2)
    p["connection"]["accounts"][1]["disabled"] = "2026-12-06 08:00:00"
    store.ingest("CONNECTION_SYNCED", p, 30)
    assert state(store) == [(900, True)]
    store.ingest("CONNECTION_SYNCED", synced(ETF, wid=3), 30)  # enabled again
    assert state(store) == [(900, False)]
