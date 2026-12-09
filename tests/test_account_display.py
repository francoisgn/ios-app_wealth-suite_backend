"""#38: the Powens `display` flag is exposed in /api/accounts and does not change the totals (operator, 2026-12-09).

Source: docs.powens.com, API reference "Bank accounts" › BankAccount: `display` (Boolean), "Whether the bank account
should be presented"; the app decides what to do with it.
"""

import pytest
from test_history import synced

from powens_webhook.store import Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "state.db")


def account(store, acc_id=11):
    return next(a for a in store.accounts() if a["id"] == acc_id)


@pytest.mark.parametrize(("sent", "exposed"), [(False, False), (True, True), (None, None), ("yes", None)])
def test_display_is_exposed_as_powens_sends_it(store, sent, exposed):
    store.ingest("CONNECTION_SYNCED", synced(display=sent), 30)
    assert account(store)["display"] is exposed


def test_display_absent_is_null(store):
    store.ingest("CONNECTION_SYNCED", synced(), 30)
    assert account(store)["display"] is None


def test_hidden_account_still_counts_in_the_totals(store):
    store.ingest("CONNECTION_SYNCED", synced(wid=1), 30)
    shown = store.summary()
    store.ingest("CONNECTION_SYNCED", synced(wid=2, display=False), 30)
    assert store.summary()["net_worth"] == shown["net_worth"]
    assert store.summary()["accounts"] == shown["accounts"]
