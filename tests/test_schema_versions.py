"""The schema versions chain (PRAGMA user_version): 1 = feed type and coming (#37), 2 = investment history (#18).

A database written by any earlier build opens with nothing lost, whatever version it stopped at.
"""

import sqlite3

import pytest
from test_feed_type_deleted import OLD_FEED
from test_investment_history import ETF, FUND, synced

from powens_webhook.store import Store

# what version 2 added: a database of the build before it has none of these
BEFORE_2 = "DROP TABLE investment_history; DROP TABLE investment_unitvalues; DROP TABLE investment_backfill;"
EDIT = {
    "id": "e1",
    "kind": "account",
    "item": 12,
    "field": "assignment",
    "op": "set",
    "value": {"owner": "me", "share": 100},
    "made_at": "2026-12-05T10:00:00Z",
}


def version(path):
    with sqlite3.connect(path) as db:
        return db.execute("PRAGMA user_version").fetchone()[0]


def first_sync():
    payload = synced(ETF, FUND, wid=1)
    payload["connection"]["accounts"][0]["transactions"][0]["type"] = "card"  # transaction 100
    return payload


def written_by(path, build, *, account_deleted=False):
    """A database as the build at schema version `build` left it, holding two positions on account 12."""
    store = Store(path)
    store.ingest("CONNECTION_SYNCED", first_sync(), 30)
    assert store.apply_edits([EDIT]) == [{"id": "e1", "status": "applied"}]
    if account_deleted:
        payload = synced(ETF, FUND, wid=2)
        payload["connection"]["accounts"][1]["deleted"] = "2026-12-06 08:00:00"
        store.ingest("CONNECTION_SYNCED", payload, 30)
    with sqlite3.connect(path) as db:
        db.executescript(BEFORE_2)
        if build < 1:
            db.executescript(OLD_FEED)
        db.execute(f"PRAGMA user_version = {build}")
    return path


def kept(store):
    """Everything the earlier builds stored and serve."""
    return {
        "accounts": store.accounts(),
        "transactions": store.transactions(None, None, 1000),
        "balances": store.balance_history(0, 5000),
        "pockets": store.pockets(),
        "user_data": store.user_data(0, 5000),
        "edits": store.edit_log(),
        "summary": store.summary(),
    }


def positions(store):
    return {i["id"]: (i["valuation"], i["deleted"]) for i in store.investments()}


def history(store):
    return [(r["id_investment"], r["valuation"], r["deleted"]) for r in store.investment_history(0, 5000)["rows"]]


def test_a_new_database_is_at_version_2(tmp_path):
    Store(tmp_path / "state.db")
    assert version(tmp_path / "state.db") == 2


def test_version_1_of_the_deployed_build_moves_to_2_with_nothing_lost(tmp_path):
    reference = Store(tmp_path / "reference.db")
    reference.ingest("CONNECTION_SYNCED", first_sync(), 30)
    reference.apply_edits([EDIT])
    path = written_by(tmp_path / "state.db", 1)
    with sqlite3.connect(path) as db:
        feed_before = db.execute("SELECT * FROM transaction_feed ORDER BY seq").fetchall()
        assert feed_before, "the fixture must carry transactions"
    store = Store(path)
    assert version(path) == 2
    stamps = ("observed_at", "updated_at", "applied_at", "last_webhook_at")
    assert _without(kept(store), stamps) == _without(kept(reference), stamps)
    with sqlite3.connect(path) as db:  # version 1 is not done again: no feed row moved
        assert db.execute("SELECT * FROM transaction_feed ORDER BY seq").fetchall() == feed_before
    # each stored position gets its first observation, live
    assert positions(store) == {900: (4500.0, False), 901: (500.0, False)}
    assert history(store) == [(900, 4500.0, False), (901, 500.0, False)]


def test_positions_version_1_kept_for_an_account_out_of_the_totals_arrive_deleted(tmp_path):
    # the deployed build keeps the rows of an account Powens marks deleted and hides them (#35):
    # here they are served, flagged, and never as live ones
    path = written_by(tmp_path / "state.db", 1, account_deleted=True)
    store = Store(path)
    assert version(path) == 2
    assert positions(store) == {900: (4500.0, True), 901: (500.0, True)}
    assert all(i["deleted_at"] for i in store.investments())
    assert history(store) == [(900, 4500.0, True), (901, 500.0, True)]
    assert store.pending_unitvalues() == []


def test_version_0_goes_through_1_then_2(tmp_path):
    path = written_by(tmp_path / "state.db", 0)
    with sqlite3.connect(path) as db:
        last = db.execute("SELECT MAX(seq) FROM transaction_feed").fetchone()[0]
    store = Store(path)
    assert version(path) == 2
    feed = {r["id"]: r for r in store.transactions_feed(0, 5000)["rows"]}
    # version 1: the feed rows carry type and coming, the one that gains a type is reissued
    assert sorted(feed) == sorted(t["id"] for t in store.transactions(None, None, 1000))
    assert feed[100]["type"] == "card" and feed[100]["seq"] > last
    assert all(r["coming"] is False for r in feed.values())
    # version 2: the positions enter the history
    assert history(store) == [(900, 4500.0, False), (901, 500.0, False)]


@pytest.mark.parametrize("build", [0, 1])
def test_a_migrated_database_opens_again_unchanged(tmp_path, build):
    path = written_by(tmp_path / "state.db", build, account_deleted=True)
    first = Store(path)
    seen = kept(first), first.investments(), first.investment_history(0, 5000), first.transactions_feed(0, 5000)
    again = Store(path)
    assert version(path) == 2
    assert (
        kept(again),
        again.investments(),
        again.investment_history(0, 5000),
        again.transactions_feed(0, 5000),
    ) == seen


def test_version_2_is_left_alone(tmp_path):
    path = tmp_path / "state.db"
    store = Store(path)
    store.ingest("CONNECTION_SYNCED", synced(ETF, FUND, wid=1), 30)
    store.ingest("CONNECTION_SYNCED", synced(ETF | {"valuation": 4600.0}, wid=2), 30)
    store.replace_investments([ETF | {"valuation": 4600.0}], account=12)  # 901 is gone
    seen = store.investments(), store.investment_history(0, 5000), store.transactions_feed(0, 5000), store.counts()
    again = Store(path)
    assert version(path) == 2
    assert (
        again.investments(),
        again.investment_history(0, 5000),
        again.transactions_feed(0, 5000),
        again.counts(),
    ) == seen


def test_a_version_this_build_does_not_know_is_not_lowered(tmp_path):
    path = tmp_path / "state.db"
    Store(path)
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version = 3")
    Store(path)
    assert version(path) == 3


def _without(value, keys):
    if isinstance(value, dict):
        return {k: _without(v, keys) for k, v in value.items() if k not in keys}
    if isinstance(value, list):
        return [_without(v, keys) for v in value]
    return value
