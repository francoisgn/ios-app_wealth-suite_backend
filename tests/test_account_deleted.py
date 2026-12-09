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


def test_disabled_still_wins_when_deleted_is_null(store):
    store.ingest("CONNECTION_SYNCED", synced(wid=1, disabled=True, deleted=None), 30)
    assert all(a["id"] != 11 or a["disabled"] for a in store.accounts())
