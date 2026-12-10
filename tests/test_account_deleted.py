"""An account Powens marks `deleted` (no longer found at the bank) leaves the net worth (#35).

Source: Powens docs, Transactions integration guide › Bank accounts: "when a bank account is no more found, it is
marked with a `deleted` flag and is not listed by default".
"""

import pytest
from test_history import rows, synced

from powens_webhook.store import Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "state.db")


DELETED_AT = "2026-12-01 10:00:00"


def test_deleted_account_leaves_the_net_worth(store):
    store.ingest("CONNECTION_SYNCED", synced(wid=1), 30)
    before = store.summary()
    store.ingest("CONNECTION_SYNCED", synced(wid=2, deleted=DELETED_AT), 30)
    after = store.summary()
    assert after["accounts"] == before["accounts"] - 1
    assert after["net_worth"]["EUR"] == round(before["net_worth"]["EUR"] - 1234.5, 2)


def test_deleted_account_appends_a_disabled_history_row(store):
    store.ingest("CONNECTION_SYNCED", synced(wid=1), 30)
    store.ingest("CONNECTION_SYNCED", synced(wid=2, deleted=DELETED_AT), 30)
    last = [r for r in rows(store) if r["id_account"] == 11][-1]
    assert last["disabled"] is True


def test_deleted_account_keeps_its_transactions(store):
    store.ingest("CONNECTION_SYNCED", synced(wid=1), 30)
    kept = [t["id"] for t in store.transactions_feed(0, 5000)["rows"] if not t["deleted"]]
    store.ingest("CONNECTION_SYNCED", synced(wid=2, deleted=DELETED_AT), 30)
    feed = store.transactions_feed(0, 5000)["rows"]
    assert [t["id"] for t in feed if not t["deleted"]] == kept
    assert not any(t["deleted"] for t in feed)


def test_account_found_again_counts_again(store):
    store.ingest("CONNECTION_SYNCED", synced(wid=1), 30)
    first = store.summary()
    store.ingest("CONNECTION_SYNCED", synced(wid=2, deleted=DELETED_AT), 30)
    store.ingest("CONNECTION_SYNCED", synced(wid=3, deleted=None), 30)
    assert store.summary()["net_worth"] == first["net_worth"]
    assert [r["disabled"] for r in rows(store) if r["id_account"] == 11] == [False, True, False]


@pytest.mark.parametrize("value", [None, False, ""])
def test_empty_deleted_keeps_the_account_counted(store, value):
    store.ingest("CONNECTION_SYNCED", synced(wid=1), 30)
    first = store.summary()
    store.ingest("CONNECTION_SYNCED", synced(wid=2, deleted=value), 30)
    assert store.summary() == first | {"last_webhook_at": store.summary()["last_webhook_at"]}
    assert [r["disabled"] for r in rows(store) if r["id_account"] == 11] == [False]


def _investment_accounts(store):
    """Accounts with a live position: one that left stays listed, flagged `deleted` (#18)."""
    return {i["id_account"] for i in store.investments() if not i["deleted"]}


def test_positions_of_a_deleted_account_leave_the_investments(store):
    store.ingest("CONNECTION_SYNCED", synced(wid=1), 30)
    accounts = _investment_accounts(store)
    assert accounts, "the fixture must carry positions"
    acc = next(iter(accounts))
    payload = synced(wid=2)
    for a in payload["connection"]["accounts"]:
        if a["id"] == acc:
            a["deleted"] = DELETED_AT
    store.ingest("CONNECTION_SYNCED", payload, 30)
    assert acc not in _investment_accounts(store)
