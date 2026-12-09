"""#37: the feed carries the Powens `type` and `coming`; #34: a transaction Powens marks `deleted` is tombstoned.

Source: docs.powens.com, API reference "Bank transactions" › Transaction object: `type` (TransactionType string,
e.g. `summary_card` "Monthly debit of a deferred card"), `coming` (Boolean, "not yet been posted to the account"),
`deleted` (DateTime or null, "this transaction has been removed from the bank").
"""

import json
import sqlite3

import pytest
from test_transactions_feed import feed, ids, synced

from powens_webhook.store import Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "state.db")


TX = [
    {"id": 100, "date": "2026-12-01", "value": -12.3, "wording": "CB BOULANGERIE", "type": "deferred_card"},
    {"id": 101, "date": "2026-12-03", "value": -480.0, "wording": "RELEVE CARTE", "type": "summary_card"},
    {"id": 102, "date": "2026-12-04", "value": -9.9, "wording": "PENDING", "type": "card", "coming": True},
]


# transaction_feed as the previous version created it (rebuilt rather than DROP COLUMN, missing on older SQLite)
OLD_FEED = """
CREATE TABLE old_feed (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id INTEGER NOT NULL UNIQUE,
    id_account INTEGER NOT NULL,
    date TEXT,
    value REAL,
    wording TEXT,
    deleted INTEGER NOT NULL DEFAULT 0
);
INSERT INTO old_feed (seq, id, id_account, date, value, wording, deleted)
    SELECT seq, id, id_account, date, value, wording, deleted FROM transaction_feed;
DROP TABLE transaction_feed;
ALTER TABLE old_feed RENAME TO transaction_feed;
"""


def by_id(store):
    return {r["id"]: r for r in feed(store)["rows"]}


def test_feed_rows_carry_type_and_coming(store):
    store.ingest("CONNECTION_SYNCED", synced(1, TX), 30)
    rows = by_id(store)
    assert [(rows[i]["type"], rows[i]["coming"]) for i in (100, 101, 102)] == [
        ("deferred_card", False),
        ("summary_card", False),
        ("card", True),
    ]


def test_missing_type_and_coming_are_null_and_false(store):
    store.ingest("CONNECTION_SYNCED", synced(1), 30)
    assert {(r["type"], r["coming"]) for r in feed(store)["rows"]} == {(None, False)}


def test_unknown_type_passes_through(store):
    store.ingest("CONNECTION_SYNCED", synced(1, [TX[0] | {"type": "brand_new_kind"}]), 30)
    assert by_id(store)[100]["type"] == "brand_new_kind"


@pytest.mark.parametrize("change", [{"type": "card"}, {"coming": True}])
def test_a_type_or_coming_change_moves_the_row(store, change):
    store.ingest("CONNECTION_SYNCED", synced(1, [TX[0]]), 30)
    store.ingest("CONNECTION_SYNCED", synced(2, [TX[0] | change]), 30)
    page = feed(store)
    assert [r["seq"] for r in page["rows"]] == [2]


def test_a_posted_transaction_stops_being_coming(store):
    store.ingest("CONNECTION_SYNCED", synced(1, [TX[2]]), 30)
    store.ingest("CONNECTION_SYNCED", synced(2, [TX[2] | {"coming": False}]), 30)
    assert by_id(store)[102]["coming"] is False


def test_a_transaction_powens_deletes_becomes_a_tombstone(store):
    store.ingest("CONNECTION_SYNCED", synced(1, TX[:2]), 30)
    store.ingest("CONNECTION_SYNCED", synced(2, [TX[0] | {"deleted": "2026-12-05 08:00:00"}]), 30)
    page = feed(store)
    assert ids(page) == [(101, False), (100, True)]
    assert page["rows"][-1] | {"seq": 0} == {
        "seq": 0,
        "id": 100,
        "id_account": 11,
        "date": None,
        "value": None,
        "wording": None,
        "type": None,
        "coming": False,
        "deleted": True,
    }
    assert [t["id"] for t in store.transactions(None, None, 100)] == [101]


def test_a_deleted_resend_writes_the_tombstone_once(store):
    store.ingest("CONNECTION_SYNCED", synced(1, [TX[0]]), 30)
    gone = [TX[0] | {"deleted": "2026-12-05 08:00:00"}]
    store.ingest("CONNECTION_SYNCED", synced(2, gone), 30)
    store.ingest("CONNECTION_SYNCED", synced(3, gone), 30)
    assert [r["seq"] for r in feed(store)["rows"]] == [2]


def test_a_deleted_transaction_never_seen_leaves_no_row(store):
    store.ingest("CONNECTION_SYNCED", synced(1, [TX[0] | {"deleted": "2026-12-05 08:00:00"}]), 30)
    assert feed(store)["rows"] == []
    assert store.transactions(None, None, 100) == []


@pytest.mark.parametrize("value", [None, False, ""])
def test_an_empty_deleted_flag_keeps_the_transaction(store, value):
    store.ingest("CONNECTION_SYNCED", synced(1, [TX[0] | {"deleted": value}]), 30)
    assert ids(feed(store)) == [(100, False)]


def test_a_deleted_transaction_found_again_comes_back_live(store):
    store.ingest("CONNECTION_SYNCED", synced(1, [TX[0]]), 30)
    store.ingest("CONNECTION_SYNCED", synced(2, [TX[0] | {"deleted": "2026-12-05 08:00:00"}]), 30)
    store.ingest("CONNECTION_SYNCED", synced(3, [TX[0] | {"deleted": None}]), 30)
    assert ids(feed(store)) == [(100, False)]
    assert by_id(store)[100]["type"] == "deferred_card"


def test_a_feed_stored_before_type_and_coming_is_reissued_with_them(tmp_path):
    path = tmp_path / "state.db"
    store = Store(path)
    store.ingest("CONNECTION_SYNCED", synced(1, TX[:2]), 30)
    # the database as the previous version left it: no type or coming column
    with sqlite3.connect(path) as db:
        db.executescript(OLD_FEED)
        db.execute("PRAGMA user_version = 0")
    store = Store(path)
    rows = feed(store)["rows"]
    assert [(r["id"], r["type"], r["seq"] > 2) for r in rows] == [
        (100, "deferred_card", True),
        (101, "summary_card", True),
    ]
    Store(path)
    assert feed(Store(path))["rows"] == rows


def test_the_raw_payload_is_the_source_of_type_on_migration(tmp_path):
    path = tmp_path / "state.db"
    Store(path)
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE transaction_feed")
        db.execute(
            "INSERT INTO transactions (id, id_account, date, value, wording, raw)"
            " VALUES (5, 11, '2026-12-01', -1, 'X', ?)",
            (json.dumps({"id": 5, "type": "summary_card", "coming": False}),),
        )
    assert [(r["id"], r["type"]) for r in feed(Store(path))["rows"]] == [(5, "summary_card")]


def test_a_transaction_stored_already_deleted_is_removed_on_migration(tmp_path):
    path = tmp_path / "state.db"
    Store(path)
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE transaction_feed")
        for tid, raw in [(5, {"id": 5}), (6, {"id": 6, "deleted": "2026-12-01 08:00:00"})]:
            db.execute(
                "INSERT INTO transactions (id, id_account, date, value, wording, raw)"
                " VALUES (?, 11, '2026-12-01', -1, 'X', ?)",
                (tid, json.dumps(raw)),
            )
    store = Store(path)
    assert ids(feed(store)) == [(5, False)]
    assert [t["id"] for t in store.transactions(None, None, 100)] == [5]


def test_a_reissue_interrupted_after_the_columns_were_added_runs_again(tmp_path):
    path = tmp_path / "state.db"
    store = Store(path)
    store.ingest("CONNECTION_SYNCED", synced(1, TX[:2]), 30)
    # the previous start added the columns, then stopped before reissuing: rows without type, version 0
    with sqlite3.connect(path) as db:
        db.execute("UPDATE transaction_feed SET type = NULL")
        db.execute("PRAGMA user_version = 0")
    rows = feed(Store(path))["rows"]
    assert [(r["id"], r["type"], r["seq"]) for r in rows] == [(100, "deferred_card", 3), (101, "summary_card", 4)]
    assert feed(Store(path))["rows"] == rows
