"""#44: `summary()` carries `oldest_transaction_date`, the earliest date among live feed rows of counted accounts."""

import pytest
from test_transactions_feed import synced

from powens_webhook.store import Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "state.db")


def tx(tid, date, **extra):
    return {"id": tid, "date": date, "value": -1.0, "wording": "W"} | extra


def two_accounts(wid, first, second, **acc_over):
    p = synced(wid, first, **acc_over)
    p["connection"]["accounts"][1]["transactions"] = second
    return p


def test_empty_store_is_null(store):
    assert store.summary()["oldest_transaction_date"] is None


def test_no_transaction_is_null(store):
    store.ingest("CONNECTION_SYNCED", two_accounts(1, [], []), 30)
    assert store.summary()["oldest_transaction_date"] is None


def test_the_minimum_over_several_accounts(store):
    store.ingest(
        "CONNECTION_SYNCED", two_accounts(1, [tx(1, "2026-12-01"), tx(2, "2026-10-05")], [tx(3, "2025-03-09")]), 30
    )
    assert store.summary()["oldest_transaction_date"] == "2025-03-09"


def test_a_disabled_account_is_ignored(store):
    p = two_accounts(1, [tx(1, "2026-12-01")], [tx(3, "2025-03-09")])
    p["connection"]["accounts"][1]["disabled"] = True
    store.ingest("CONNECTION_SYNCED", p, 30)
    assert store.summary()["oldest_transaction_date"] == "2026-12-01"


def test_a_deleted_account_is_ignored(store):
    store.ingest("CONNECTION_SYNCED", two_accounts(1, [tx(1, "2026-12-01")], [tx(3, "2025-03-09")]), 30)
    p = two_accounts(2, [tx(1, "2026-12-01")], [tx(3, "2025-03-09")])
    p["connection"]["accounts"][1]["deleted"] = "2026-12-05 08:00:00"
    store.ingest("CONNECTION_SYNCED", p, 30)
    assert store.summary()["oldest_transaction_date"] == "2026-12-01"


def test_a_deleted_transaction_is_ignored(store):
    store.ingest("CONNECTION_SYNCED", synced(1, [tx(1, "2026-12-01"), tx(2, "2025-01-02")]), 30)
    store.ingest("CONNECTION_SYNCED", synced(2, [tx(2, "2025-01-02", deleted="2026-12-05 08:00:00")]), 30)
    assert store.summary()["oldest_transaction_date"] == "2026-12-01"
