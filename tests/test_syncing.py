"""A connection whose sync is in progress is flagged `syncing: true` in `GET /api/summary` (#53), and a refused
webhook says why in the log.

Powens documents no in-progress indicator on a connection (docs.powens.com, API reference "Connections": `state`,
`last_update`, `next_try`, `active`), so there are two cases, all offline here (a fake Powens over MockTransport):
(a) Powens lists a connection the store has never received, (b) `POST /api/sync` asked for a sync and no accepted
`CONNECTION_SYNCED` has come since, for at most `SYNC_TIMEOUT_SECONDS`.
"""

import json
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from starlette.testclient import TestClient
from test_app import MTLS, SYNCED, settings, signed

from powens_webhook.powens import PowensClient
from powens_webhook.server import create_app
from powens_webhook.store import SYNC_TIMEOUT_SECONDS, Store

TOKEN = "usertoken-LEAK"
PATH = "/webhook/CONNECTION_SYNCED"


class Powens:
    """Offline Powens: lists connections, accepts the refresh, can be told to fail."""

    def __init__(self, tmp_path, listed=(), user=True):
        self.listed = list(listed)
        self.fail = False
        self.hang = False
        self.calls = []
        self.settings = settings(tmp_path)
        if user:
            self.settings.user_file.write_text(json.dumps({"id_user": 7, "auth_token": TOKEN}))
        self.client = PowensClient(self.settings, transport=httpx.MockTransport(self.handle))
        self.client.list_ttl = 0  # no cache unless a test asks for it
        self.timeouts = []
        self.params = []
        self.app = TestClient(create_app(self.settings, self.client))

    def handle(self, request):
        self.calls.append((request.method, request.url.path))
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        if self.fail:
            return httpx.Response(500, json={"description": "LEAK bank body"})
        if request.method == "GET" and request.url.path == "/2.0/users/me/connections":
            self.timeouts.append(request.extensions["timeout"])
            self.params.append(dict(request.url.params))
            if self.hang:
                raise httpx.ReadTimeout("hang", request=request)
            return httpx.Response(200, json={"connections": self.listed})
        # the investment follow-up of an accepted webhook, and the refresh PUT
        return httpx.Response(200, json={"investments": [], "investmentvalues": []})

    def summary(self):
        return self.app.get("/api/summary", headers=MTLS).json()

    def post_synced(self, payload=SYNCED):
        body = json.dumps(payload).encode()
        return self.app.post(PATH, content=body, headers=signed(PATH, body))


def listed(cid, state=None, last_update=None):
    return {
        "id": cid,
        "id_user": 7,
        "id_connector": 40,
        "state": state,
        "last_update": last_update,
        "connector": {"id": 40, "name": "Banque Neuve"},
    }


@pytest.fixture
def powens(tmp_path):
    return Powens(tmp_path, [listed(5)])


def by_id(summary):
    return {c["id"]: c for c in summary["connections"]}


# --- (a) criterion 1


def test_connection_unknown_to_the_store_is_listed_syncing(powens):
    assert powens.summary()["connections"] == [
        {"id": 5, "connector": "Banque Neuve", "state": None, "error": None, "last_update": None, "syncing": True}
    ]


def test_powens_state_is_passed_through_untouched(tmp_path):
    p = Powens(tmp_path, [listed(5, state="SCARequired")])
    assert by_id(p.summary())[5]["state"] == "SCARequired"


def test_unreadable_powens_entries_are_ignored(tmp_path):
    p = Powens(tmp_path, [listed(5), {"id": "x"}, "junk", {"id": True}])
    assert [c["id"] for c in p.summary()["connections"]] == [5]


def test_powens_last_update_means_not_syncing_and_passes_through(tmp_path):
    # a connection Powens already synced, whose webhook was lost or refused (2026-12-11), must not spin forever
    p = Powens(tmp_path, [listed(5, last_update="2026-12-11 05:07:00")])
    assert p.summary()["connections"] == [
        {
            "id": 5,
            "connector": "Banque Neuve",
            "state": None,
            "error": None,
            "last_update": "2026-12-11 05:07:00",
            "syncing": False,
        }
    ]


@pytest.mark.parametrize("state", ["wrongpass", "validating", "SCARequired", "somethingNew"])
def test_a_failed_first_sync_is_not_syncing_and_keeps_its_state(tmp_path, state):
    # Powens: `state` is set "If the last update failed" (connections page): the app shows its words and Repair
    p = Powens(tmp_path, [listed(5, state=state)])
    got = p.summary()["connections"]
    assert got[0]["state"] == state and got[0]["syncing"] is False and got[0]["last_update"] is None


def test_only_a_null_state_and_a_null_last_update_is_a_first_sync(tmp_path):
    p = Powens(tmp_path, [listed(5), listed(6, state="wrongpass"), listed(7, last_update="2026-12-11 05:07:00")])
    assert {c["id"]: c["syncing"] for c in p.summary()["connections"]} == {5: True, 6: False, 7: False}


def test_connector_name_comes_from_the_expanded_connector(tmp_path):
    p = Powens(
        tmp_path,
        [
            listed(5) | {"connector": None},
            listed(6) | {"connector": {"name": 7}},
            listed(8),
            listed(9) | {"connector": "x"},
        ],
    )
    assert p.summary()["connections"][0]["connector"] is None
    assert by_id(p.summary())[6]["connector"] is None
    assert by_id(p.summary())[8]["connector"] == "Banque Neuve"
    assert by_id(p.summary())[9]["connector"] is None
    assert p.params[0] == {"limit": "1000", "expand": "connector"}


# --- criterion 2


def test_first_accepted_sync_lists_it_once_in_its_stored_state(tmp_path):
    p = Powens(tmp_path, [listed(3), listed(5)])
    assert by_id(p.summary())[3]["syncing"] is True
    assert p.post_synced().status_code == 200
    got = p.summary()["connections"]
    assert [c["id"] for c in got].count(3) == 1
    stored = by_id(p.summary())[3]
    assert stored["connector"] == "Banque Test" and stored["last_update"] == "2026-12-06 10:00:00"
    assert stored.get("syncing") is False
    assert by_id(p.summary())[5]["syncing"] is True  # the other one is still unseen


# --- criterion 3


def test_powens_failing_answers_from_the_store_and_logs(tmp_path, caplog):
    p = Powens(tmp_path, [listed(5)])
    p.post_synced()
    p.fail = True
    caplog.set_level(logging.INFO, logger="powens_webhook")
    got = p.summary()
    assert [c["id"] for c in got["connections"]] == [3] and got["accounts"] == 2
    assert not any(c.get("syncing") for c in got["connections"])
    assert "connections" in caplog.text and "500" in caplog.text
    assert "LEAK" not in caplog.text and TOKEN not in caplog.text


def test_powens_hanging_is_cut_short_and_answers_from_the_store(tmp_path, caplog):
    p = Powens(tmp_path, [listed(5)])
    p.post_synced()
    p.hang = True
    caplog.set_level(logging.INFO, logger="powens_webhook")
    got = p.summary()
    assert [c["id"] for c in got["connections"]] == [3]
    assert "ReadTimeout" in caplog.text and TOKEN not in caplog.text
    # the list call has its own short timeout, not the client's 30 s
    assert p.timeouts[-1] == {"connect": 3.0, "read": 3.0, "write": 3.0, "pool": 3.0}


def test_list_is_cached_for_a_few_seconds(tmp_path):
    p = Powens(tmp_path, [listed(5)])
    now = [100.0]
    p.client.list_ttl, p.client.clock = 5, lambda: now[0]
    assert [c["id"] for c in p.summary()["connections"]] == [5]
    p.listed = [listed(5), listed(6)]
    now[0] = 104.9
    assert [c["id"] for c in p.summary()["connections"]] == [5] and len(p.timeouts) == 1
    now[0] = 105.1
    assert [c["id"] for c in p.summary()["connections"]] == [5, 6] and len(p.timeouts) == 2


def test_a_failed_list_is_not_cached(tmp_path):
    p = Powens(tmp_path, [listed(5)])
    p.client.list_ttl = 5
    p.fail = True
    assert p.summary()["connections"] == []
    p.fail = False
    assert [c["id"] for c in p.summary()["connections"]] == [5]


@pytest.mark.parametrize("content", ["{not json LEAK", "[1]", '{"id_user": 7}', '"LEAK"', ""])
def test_unreadable_user_file_answers_from_the_store(tmp_path, caplog, content):
    p = Powens(tmp_path, [listed(5)])
    p.post_synced()
    p.settings.user_file.write_text(content)
    caplog.set_level(logging.INFO, logger="powens_webhook")
    r = p.app.get("/api/summary", headers=MTLS)
    assert r.status_code == 200 and [c["id"] for c in r.json()["connections"]] == [3]
    assert "summary" in caplog.text and "LEAK" not in caplog.text and TOKEN not in caplog.text


def test_cache_is_per_user(tmp_path):
    p = Powens(tmp_path, [listed(5)])
    p.client.list_ttl = 5
    assert [c["id"] for c in p.summary()["connections"]] == [5]
    p.settings.user_file.write_text(json.dumps({"id_user": 8, "auth_token": TOKEN}))  # the user was replaced
    p.listed = [listed(9)]
    assert [c["id"] for c in p.summary()["connections"]] == [9] and len(p.timeouts) == 2


def test_no_user_token_no_syncing_entry_no_error(tmp_path, caplog):
    p = Powens(tmp_path, [listed(5)], user=False)
    caplog.set_level(logging.INFO, logger="powens_webhook")
    r = p.app.get("/api/summary", headers=MTLS)
    assert r.status_code == 200 and r.json()["connections"] == []
    assert p.calls == []
    assert TOKEN not in caplog.text


def test_unauthenticated_api_is_still_403(powens):
    assert powens.app.get("/api/summary").status_code == 403
    assert powens.calls == []


# --- (b)


def test_requested_sync_flags_the_stored_connection_until_its_webhook(tmp_path):
    p = Powens(tmp_path, [listed(3)])
    p.post_synced()
    assert by_id(p.summary())[3]["syncing"] is False
    assert p.app.post("/api/sync", headers=MTLS).status_code == 202
    assert by_id(p.summary())[3]["syncing"] is True
    assert p.post_synced(SYNCED | {"id_webhook_data": 43}).status_code == 200  # a new delivery, not a replay
    assert by_id(p.summary())[3]["syncing"] is False


def test_failed_sync_request_flags_nothing(tmp_path):
    p = Powens(tmp_path, [listed(3)])
    p.post_synced()
    p.fail = True
    assert p.app.post("/api/sync", headers=MTLS).status_code == 502
    p.fail = False
    assert by_id(p.summary())[3]["syncing"] is False


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "state.db")
    s.ingest("CONNECTION_SYNCED", SYNCED, 30)
    return s


def test_request_expires_after_the_timeout(store):
    t0 = datetime.now(UTC) + timedelta(seconds=1)  # after the fixture's own accepted sync
    store.mark_sync_requested([3], t0)
    just_before = t0 + timedelta(seconds=SYNC_TIMEOUT_SECONDS - 1)
    assert store.connections(now=just_before)[0]["syncing"] is True
    assert store.connections(now=t0 + timedelta(seconds=SYNC_TIMEOUT_SECONDS))[0]["syncing"] is False


def test_webhook_during_the_request_is_not_undone_by_the_late_mark(store):
    # the refresh call is synchronous: its webhook can land before the backend records the request
    t0 = datetime.now(UTC) - timedelta(seconds=1)
    store.ingest("CONNECTION_SYNCED", SYNCED | {"id_webhook_data": 43}, 30)
    store.mark_sync_requested([3], t0)
    assert store.connections()[0]["syncing"] is False


def test_request_for_a_connection_the_store_never_saw_adds_no_row(store):
    store.mark_sync_requested([99], datetime.now(UTC))
    assert [c["id"] for c in store.connections()] == [3]


def test_duplicate_listed_ids_and_stored_ones_never_duplicate(store):
    got = store.connections(listed=[listed(3), listed(5), listed(5)])
    assert [c["id"] for c in got] == [3, 5]


# --- criterion 4


def refused(client, caplog, headers, body=b"{}"):
    caplog.set_level(logging.INFO, logger="powens_webhook")
    caplog.clear()
    assert client.post(PATH, content=body, headers=headers).status_code == 401
    return [r.getMessage() for r in caplog.records if r.name == "powens_webhook"]


def test_each_refusal_has_its_own_reason_and_leaks_nothing(powens, caplog):
    c = powens.app
    body = json.dumps({"secret_body": "LEAK-BODY"}).encode()
    good = signed(PATH, body)
    stale = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    cases = {
        "missing BI-Signature": {"BI-Signature-Date": good["BI-Signature-Date"]},
        "missing BI-Signature-Date": {"BI-Signature": good["BI-Signature"]},
        "unreadable date": good | {"BI-Signature-Date": "yesterday"},
        "stale date": signed(PATH, body, date=stale),
        "HMAC mismatch": good | {"BI-Signature": "AAAA" + good["BI-Signature"][4:]},
    }
    seen = {}
    for reason, headers in cases.items():
        lines = refused(c, caplog, headers, body)
        assert lines == [f"webhook CONNECTION_SYNCED refused: {reason}"], reason
        for secret in (good["BI-Signature"], "LEAK-BODY", TOKEN):
            assert secret not in caplog.text
        seen[reason] = lines[0]
    assert len(set(seen.values())) == len(cases)
