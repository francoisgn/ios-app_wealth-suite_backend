"""SQLite store: raw webhook events (idempotent on id_webhook_data) and the current state derived from them."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sqlite3
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from . import extras

log = logging.getLogger("powens_webhook.store")

SCHEMA = """
PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    id_webhook_data INTEGER UNIQUE,
    event TEXT NOT NULL,
    received_at TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS connections (
    id INTEGER PRIMARY KEY,
    id_user INTEGER,
    connector TEXT,
    state TEXT,
    error TEXT,
    last_update TEXT,
    raw TEXT NOT NULL
);
-- ids only, no bank data: connections and accounts a webhook of another Powens user named (#54), so that rows of
-- theirs arriving in any order stay out of the views
CREATE TABLE IF NOT EXISTS other_user_ids (
    kind TEXT NOT NULL,
    id INTEGER NOT NULL,
    id_user INTEGER NOT NULL,
    PRIMARY KEY (kind, id)
);
-- #53: per connection, when a sync was last requested and when a CONNECTION_SYNCED was last accepted: syncing while the
-- request is newer than the sync (and younger than SYNC_TIMEOUT_SECONDS)
CREATE TABLE IF NOT EXISTS sync_state (
    id_connection INTEGER PRIMARY KEY,
    requested_at TEXT,
    synced_at TEXT
);
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY,
    id_connection INTEGER,
    name TEXT,
    type TEXT,
    balance REAL,
    currency TEXT,
    iban TEXT,
    disabled INTEGER NOT NULL DEFAULT 0,
    last_update TEXT,
    raw TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY,
    id_account INTEGER NOT NULL,
    date TEXT,
    value REAL,
    wording TEXT,
    raw TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS transactions_account_date ON transactions (id_account, date);
-- one row per transaction id, moved to a new seq on every insert, change or delete (tombstone): the phone's feed (#32)
-- type: Powens TransactionType (e.g. summary_card, the monthly debit of a deferred card); coming: not yet posted (#37)
CREATE TABLE IF NOT EXISTS transaction_feed (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id INTEGER NOT NULL UNIQUE,
    id_account INTEGER NOT NULL,
    date TEXT,
    value REAL,
    wording TEXT,
    deleted INTEGER NOT NULL DEFAULT 0,
    type TEXT,
    coming INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS investments (
    id INTEGER PRIMARY KEY,
    id_account INTEGER NOT NULL,
    label TEXT,
    code TEXT,
    quantity REAL,
    unitvalue REAL,
    valuation REAL,
    diff REAL,
    raw TEXT NOT NULL
);
-- append-only: one row each time an account's balance, currency, type or disabled flag changes;
-- the app computes days, totals and changes from it (local-first, app repo docs/DECISIONS.md)
CREATE TABLE IF NOT EXISTS balance_history (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id_account INTEGER NOT NULL,
    observed_at TEXT NOT NULL,
    balance REAL,
    currency TEXT,
    type TEXT,
    disabled INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS balance_history_account ON balance_history (id_account, seq);
-- append-only: one row each time a position's quantity, unitprice, unitvalue, valuation or deleted flag changes;
-- vdate, code, label, currency (the account's) and asset_category are copied along, not tracked
CREATE TABLE IF NOT EXISTS investment_history (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id_investment INTEGER NOT NULL,
    id_account INTEGER NOT NULL,
    observed_at TEXT NOT NULL,
    vdate TEXT,
    code TEXT,
    label TEXT,
    quantity REAL,
    unitprice REAL,
    unitvalue REAL,
    valuation REAL,
    currency TEXT,
    asset_category TEXT,
    deleted INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS investment_history_position ON investment_history (id_investment, seq);
-- unit values Powens collected before this store saw the position (GET /investments/{id}/history), pulled once
CREATE TABLE IF NOT EXISTS investment_unitvalues (
    id_investment INTEGER NOT NULL,
    vdate TEXT NOT NULL,
    unitvalue REAL,
    PRIMARY KEY (id_investment, vdate)
);
-- one row per position whose unit-value history was asked for: done_at null = still to pull;
-- attempt orders the retries (a counter, not a time: the position tried longest ago comes first)
CREATE TABLE IF NOT EXISTS investment_backfill (
    id_investment INTEGER PRIMARY KEY,
    attempt INTEGER NOT NULL,
    done_at TEXT
);
-- the phone's edits (write API, #11): current value per (kind, item, field), a trace of every change,
-- and the ids already applied (a replayed edit is a no-op)
CREATE TABLE IF NOT EXISTS user_data_seq (seq INTEGER PRIMARY KEY AUTOINCREMENT);
CREATE TABLE IF NOT EXISTS user_data (
    kind TEXT NOT NULL,
    item TEXT NOT NULL,
    field TEXT NOT NULL,
    value TEXT,
    source TEXT,
    updated_at TEXT NOT NULL,
    seq INTEGER NOT NULL UNIQUE,
    PRIMARY KEY (kind, item, field)
);
CREATE TABLE IF NOT EXISTS edit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    edit_id TEXT,
    kind TEXT NOT NULL,
    item TEXT NOT NULL,
    field TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    old_source TEXT,
    source TEXT,
    actor TEXT NOT NULL,
    made_at TEXT,
    applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS applied_edits (id TEXT PRIMARY KEY, digest TEXT NOT NULL, applied_at TEXT NOT NULL);
"""

# PRAGMA user_version once `Store` has opened the database: 1 = feed type and coming (#37), 2 = investment history (#18)
SCHEMA_VERSION = 2
# #53: a requested sync (`POST /api/sync`) shows a connection as `syncing` until its next accepted CONNECTION_SYNCED, or
# at most this long. Powens documents no sync duration (docs.powens.com, API reference "Connections"); 10 minutes
# covers a slow bank and stops a lost webhook from showing a connection as syncing forever.
SYNC_TIMEOUT_SECONDS = 600

# an investment_history row is appended when one of these differs from the position's last row
_TRACKED = ("quantity", "unitprice", "unitvalue", "valuation", "deleted")
_HISTORY_INSERT = (
    "INSERT INTO investment_history (id_investment, id_account, observed_at, vdate, code, label, quantity,"
    " unitprice, unitvalue, valuation, currency, asset_category, deleted) VALUES (:id_investment, :id_account,"
    " :observed_at, :vdate, :code, :label, :quantity, :unitprice, :unitvalue, :valuation, :currency,"
    " :asset_category, :deleted)"
)


class UnusableList(ValueError):
    """A list from the Powens API that cannot be applied as a whole portfolio (the message carries no bank data)."""


def _when(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _currency(obj: dict[str, Any]) -> str | None:
    cur = obj.get("currency")
    if isinstance(cur, dict):
        return cur.get("id")
    return cur


class Store:
    def __init__(self, path: Path, current_user: Callable[[], int | None] | None = None) -> None:
        """`current_user`: the configured Powens user's id, asked at every read (the user file can change under a
        running app). Rows of another user stay in the file but are never served, counted or ingested (#54).
        None, or an id that is not an integer, means no filtering: tests, first run."""
        self.path = path
        self._current_user = current_user
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as db:
            # schema versions (PRAGMA user_version), applied in order, each stamped only once its data is in place,
            # in the same transaction: an interrupted start does its step again on the next one.
            version = db.execute("PRAGMA user_version").fetchone()[0]
            # investment_backfill as an unreleased commit of #18 created it (no `attempt`, done_at NOT NULL):
            # rebuilt empty, the unit values are pulled again (idempotent)
            columns = [r["name"] for r in db.execute("PRAGMA table_info(investment_backfill)")]
            if columns and "attempt" not in columns:
                db.execute("DROP TABLE investment_backfill")
            # schema version 1 (#37): feed rows carry type and coming. A feed stored before it gets both columns and
            # every live row is reissued once.
            had_feed = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'transaction_feed'").fetchone()
            cols = {r[1] for r in db.execute("PRAGMA table_info(transaction_feed)")}
            if had_feed and "type" not in cols:
                db.execute("ALTER TABLE transaction_feed ADD COLUMN type TEXT")
            if had_feed and "coming" not in cols:
                db.execute("ALTER TABLE transaction_feed ADD COLUMN coming INTEGER NOT NULL DEFAULT 0")
            reissue = bool(had_feed) and version < 1
            db.executescript(SCHEMA)
            extras.migrate(db)
            # accounts stored by a version without history: their current state is the first observation
            for (acc_id,) in db.execute(
                "SELECT id FROM accounts WHERE id NOT IN (SELECT id_account FROM balance_history) ORDER BY id"
            ).fetchall():
                _record_balance(db, acc_id)
            # transactions stored by a version without the feed enter it once, oldest first
            # (and, with reissue, every live row moves to the end once, now carrying its type and coming);
            # one stored while Powens already marked it deleted (#34) is removed instead
            for (tid,) in db.execute(
                "SELECT id FROM transactions WHERE ? OR id NOT IN (SELECT id FROM transaction_feed) ORDER BY date, id",
                (reissue,),
            ).fetchall():
                _settle(db, tid)
            # schema version 2 (#18): every stored position has a history. Those stored before it (looked for at
            # every start, like the feed's) enter it once, with their current values. Version 1 kept the positions
            # of an account out of the totals (deleted at the bank, #35) and hid them: they enter it deleted, so
            # that a position served is never a live one by mistake
            for row in db.execute(
                "SELECT i.*, a.disabled AS account_out FROM investments i LEFT JOIN accounts a"
                " ON a.id = i.id_account WHERE i.id NOT IN (SELECT id_investment FROM investment_history)"
                " ORDER BY i.id"
            ).fetchall():
                gone = {"deleted": True} if row["account_out"] else {}
                _record_position(db, _stored_position(row) | gone, row["id_account"])
            if version < SCHEMA_VERSION:  # a database of a later build keeps its version
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            with db:
                db.execute("PRAGMA foreign_keys = ON")
                self._other_users(db)
                yield db
        finally:
            db.close()

    def _other_users(self, db: sqlite3.Connection) -> None:
        """Temp views `other_connections` and `other_accounts`: the ids tied to a Powens user other than the
        configured one (#54). A connection stored without a user is not provably another's: it stays visible.
        Every read excludes them; the rows themselves are never touched."""
        uid = self._current_user() if self._current_user else None
        if type(uid) is not int:
            uid = None
        # the id is an int (checked above): formatted in, since a view cannot hold a parameter
        other = f"id_user IS NOT NULL AND id_user != {uid}" if uid is not None else "0"
        named = f"id_user != {uid}" if uid is not None else "0"
        # (an `other_user_ids` table that a database lacks is created by SCHEMA before any view is read)
        db.execute(
            f"CREATE TEMP VIEW other_connections AS SELECT id FROM connections WHERE {other}"  # noqa: S608
            f" UNION SELECT id FROM main.other_user_ids WHERE kind = 'connection' AND {named}"
        )
        db.execute(
            "CREATE TEMP VIEW other_accounts AS SELECT id FROM accounts WHERE id_connection IN"  # noqa: S608
            " (SELECT id FROM other_connections)"
            f" UNION SELECT id FROM main.other_user_ids WHERE kind = 'account' AND {named}"
        )

    def refuse_other_user(self, event: str, payload: dict[str, Any]) -> dict[str, int] | None:
        """None if this webhook is for the configured user (or no user is configured). Otherwise the webhook must
        not be stored: returns `{"id_user": owner, "connections": n, "accounts": m}`, how many connections and
        accounts of other users are set aside in the store (ids and counts only, for the log). The ids the event
        names are remembered (`other_user_ids`) so that the rest of that user's events is refused in any order."""
        with self._conn() as db:
            owner = _other_users_event(db, self._current_user, event, payload)
            if owner is None:
                return None
            return {"id_user": owner} | _set_aside(db)

    # --- ingestion

    def ingest(self, event: str, payload: dict[str, Any], retention_days: int) -> bool:
        """Store and apply one webhook. False if this id_webhook_data was already ingested."""
        wid = payload.get("id_webhook_data")
        with self._conn() as db:
            if _other_users_event(db, self._current_user, event, payload) is not None:
                return False
            if wid is not None:
                seen = db.execute("SELECT 1 FROM events WHERE id_webhook_data = ?", (wid,)).fetchone()
                if seen:
                    return False
            db.execute(
                "INSERT INTO events (id_webhook_data, event, received_at, body) VALUES (?, ?, ?, ?)",
                (wid, event, _now(), json.dumps(payload, separators=(",", ":"))),
            )
            handler = _HANDLERS.get(event)
            if handler:
                handler(db, payload)
            cutoff = (datetime.now(UTC) - timedelta(days=retention_days)).isoformat()
            db.execute("DELETE FROM events WHERE received_at < ?", (cutoff,))
        return True

    # --- reads for /api

    def accounts(self) -> list[dict[str, Any]]:
        with self._conn() as db:
            rows = db.execute(
                "SELECT a.id, a.id_connection, a.name, a.type, a.balance, a.currency, a.iban, a.disabled,"
                " a.last_update, a.raw, c.connector FROM accounts a LEFT JOIN connections c ON c.id = a.id_connection"
                " WHERE a.id NOT IN (SELECT id FROM other_accounts) ORDER BY a.type, a.name"
            ).fetchall()
        out = []
        for r in rows:
            row = dict(r) | {"disabled": bool(r["disabled"])}
            raw = _loads(row.pop("raw"))
            # Powens `display` (#38): exposed as sent, a boolean or null; it does not change the totals
            shown = raw.get("display") if isinstance(raw, dict) else None
            out.append(row | {"display": shown if isinstance(shown, bool) else None, "loan": extras.loan(raw)})
        return out

    def pockets(self) -> list[dict[str, Any]]:
        """Employee-savings pockets of the accounts in the totals (#25)."""
        with self._conn() as db:
            return extras.pockets(db)

    def transactions(self, since: str | None, account: int | None, limit: int) -> list[dict[str, Any]]:
        # type: Powens' transaction type, served as stored (new values may appear, the app has a fallback)
        sql = (
            "SELECT id, id_account, date, value, wording, json_extract(raw, '$.type') AS type"
            " FROM transactions WHERE id_account NOT IN (SELECT id FROM other_accounts)"
        )
        args: list[Any] = []
        if since:
            sql += " AND date >= ?"
            args.append(since)
        if account is not None:
            sql += " AND id_account = ?"
            args.append(account)
        sql += " ORDER BY date DESC, id DESC LIMIT ?"
        args.append(limit)
        with self._conn() as db:
            return [dict(r) for r in db.execute(sql, args).fetchall()]

    def investments(self) -> list[dict[str, Any]]:
        """Every position stored, with its last known values. A position that left (Powens dated it, the
        API list no longer holds it, its account was disabled or its connection deleted) stays, with
        `deleted` true and `deleted_at`, the time this store saw it leave (operator decision, README)."""
        with self._conn() as db:
            rows = db.execute(
                "SELECT i.id, i.id_account, i.label, i.code, i.quantity, i.unitvalue, i.valuation, i.diff, i.raw,"
                " h.deleted AS gone,"
                # when it left: the first of its last run of deleted rows (a deleted position can still change)
                " (SELECT d.observed_at FROM investment_history d WHERE d.id_investment = i.id AND d.deleted = 1"
                "  AND d.seq > COALESCE((SELECT MAX(l.seq) FROM investment_history l"
                "  WHERE l.id_investment = i.id AND l.deleted = 0), 0) ORDER BY d.seq LIMIT 1) AS seen_at"
                " FROM investments i LEFT JOIN investment_history h ON h.id_investment = i.id"
                " AND h.seq = (SELECT MAX(seq) FROM investment_history WHERE id_investment = i.id)"
                " WHERE i.id_account NOT IN (SELECT id FROM other_accounts) ORDER BY i.valuation DESC, i.id"
            ).fetchall()
        out = []
        for r in rows:
            inv = dict(r)
            gone, seen_at = inv.pop("gone"), inv.pop("seen_at")
            fields = _raw_fields(_raw_object(inv.pop("raw")))
            if gone is not None:  # the history is the reference: it also knows the positions that vanished
                fields["deleted"] = bool(gone)
            out.append(inv | fields | {"deleted_at": seen_at if fields["deleted"] else None})
        return out

    def mark_sync_requested(self, ids: list[int], at: datetime) -> None:
        """A sync of these connections was asked of Powens at `at` (taken before the call: its webhook can land before
        the call returns, and a sync accepted after `at` ends the request). Only connections the store holds."""
        with self._conn() as db:
            for cid in ids:
                if db.execute("SELECT 1 FROM connections WHERE id = ?", (cid,)).fetchone():
                    db.execute(
                        "INSERT INTO sync_state (id_connection, requested_at) VALUES (?, ?)"
                        " ON CONFLICT (id_connection) DO UPDATE SET requested_at = excluded.requested_at",
                        (cid, at.isoformat()),
                    )

    def connections(
        self, listed: list[dict[str, Any]] | None = None, now: datetime | None = None
    ) -> list[dict[str, Any]]:
        """The stored connections, each with `syncing` (#53), then the ones Powens `listed` that the store has never
        received: `state`, `last_update` and the connector name (`expand=connector`) as Powens gives them, `syncing`
        only while both `state` and `last_update` are null. Powens sets `state` "If the last update failed" and
        `last_update` is the "Last successful update": a state means it failed (the app shows it), a date means it
        succeeded once; only neither is a first sync that may still be running.
        `listed` None: Powens was not asked or failed, the store answers alone."""
        now = now or datetime.now(UTC)
        with self._conn() as db:
            rows = db.execute(
                "SELECT c.id, c.connector, c.state, c.error, c.last_update, s.requested_at, s.synced_at"
                " FROM connections c LEFT JOIN sync_state s ON s.id_connection = c.id"
                " WHERE c.id NOT IN (SELECT id FROM other_connections)"
            ).fetchall()
            known = {r[0] for r in db.execute("SELECT id FROM connections")}
        out = []
        for r in rows:
            entry = dict(r)
            requested, synced = _when(entry.pop("requested_at")), _when(entry.pop("synced_at"))
            waiting = requested is not None and (synced is None or synced < requested)
            entry["syncing"] = waiting and (now - requested).total_seconds() < SYNC_TIMEOUT_SECONDS
            out.append(entry)
        for c in listed or []:
            if c["id"] not in known:
                known.add(c["id"])
                conn = c.get("connector")
                state, name = c.get("state"), conn.get("name") if isinstance(conn, dict) else None
                last = c.get("last_update")
                out.append(
                    {
                        "id": c["id"],
                        "connector": name if isinstance(name, str) else None,
                        "state": state if isinstance(state, str) else None,
                        "error": None,
                        "last_update": last if isinstance(last, str) else None,
                        # a failed (state) or an already successful (last_update) sync is not a first sync running
                        "syncing": not isinstance(state, str) and not isinstance(last, str),
                    }
                )
        return out

    def transactions_feed(self, after: int, limit: int) -> dict[str, Any]:
        """Transactions changed after the cursor, oldest change first; same contract as `balance_history`.

        A deleted transaction is a row with `deleted: true` and no date, value or wording.
        """
        with self._conn() as db:
            latest = db.execute("SELECT COALESCE(MAX(seq), 0) FROM transaction_feed").fetchone()[0]
            got = db.execute(
                "SELECT seq, id, id_account, date, value, wording, type, coming, deleted FROM transaction_feed"
                " WHERE seq > ? AND id_account NOT IN (SELECT id FROM other_accounts) ORDER BY seq LIMIT ?",
                (after, limit + 1),
            ).fetchall()
        rows = [dict(r) | {"coming": bool(r["coming"]), "deleted": bool(r["deleted"])} for r in got[:limit]]
        return {"rows": rows, "next": rows[-1]["seq"] if rows else after, "more": len(got) > limit, "latest": latest}

    def balance_history(self, after: int, limit: int) -> dict[str, Any]:
        """Observations with seq > after, oldest first; `next` is the cursor to pass back.

        `latest` is the highest seq stored: a client cursor above it means the database was restored
        from an older copy, and the client must pull again from 0.
        """
        with self._conn() as db:
            latest = db.execute("SELECT COALESCE(MAX(seq), 0) FROM balance_history").fetchone()[0]
            got = db.execute(
                "SELECT seq, id_account, observed_at, balance, currency, type, disabled FROM balance_history"
                " WHERE seq > ? AND id_account NOT IN (SELECT id FROM other_accounts) ORDER BY seq LIMIT ?",
                (after, limit + 1),
            ).fetchall()
        rows = [dict(r) | {"disabled": bool(r["disabled"])} for r in got[:limit]]
        return {"rows": rows, "next": rows[-1]["seq"] if rows else after, "more": len(got) > limit, "latest": latest}

    def investment_history(self, after: int, limit: int) -> dict[str, Any]:
        """Position observations with seq > after, oldest first; same cursor contract as `balance_history`."""
        with self._conn() as db:
            latest = db.execute("SELECT COALESCE(MAX(seq), 0) FROM investment_history").fetchone()[0]
            got = db.execute(
                "SELECT seq, id_investment, id_account, observed_at, vdate, code, label, quantity, unitprice,"
                " unitvalue, valuation, currency, asset_category, deleted FROM investment_history"
                " WHERE seq > ? AND id_account NOT IN (SELECT id FROM other_accounts) ORDER BY seq LIMIT ?",
                (after, limit + 1),
            ).fetchall()
        rows = [dict(r) | {"deleted": bool(r["deleted"])} for r in got[:limit]]
        return {"rows": rows, "next": rows[-1]["seq"] if rows else after, "more": len(got) > limit, "latest": latest}

    def unitvalues(self, inv_id: int) -> dict[str, Any]:
        """Unit values Powens held for a position before this store saw it; `backfilled` false = not pulled yet."""
        with self._conn() as db:
            if db.execute(
                "SELECT 1 FROM investments WHERE id = ? AND id_account IN (SELECT id FROM other_accounts)", (inv_id,)
            ).fetchone():  # another user's position: served as unknown
                return {"id_investment": inv_id, "backfilled": False, "unitvalues": []}
            done = db.execute(
                "SELECT 1 FROM investment_backfill WHERE id_investment = ? AND done_at IS NOT NULL", (inv_id,)
            ).fetchone()
            got = db.execute(
                "SELECT vdate, unitvalue FROM investment_unitvalues WHERE id_investment = ? ORDER BY vdate", (inv_id,)
            ).fetchall()
        return {"id_investment": inv_id, "backfilled": done is not None, "unitvalues": [dict(r) for r in got]}

    def counts(self) -> dict[str, int]:
        """Counts for the status command (no bank data).

        `investments` (positions stored, gone ones included) should equal `investment_history_positions`:
        every stored position has a history. `investment_history_live_positions` are those not deleted.
        """
        queries = {
            "investments": "SELECT COUNT(*) FROM investments",
            "investment_history_rows": "SELECT COUNT(*) FROM investment_history",
            "investment_history_positions": "SELECT COUNT(DISTINCT id_investment) FROM investment_history",
            "investment_history_live_positions": "SELECT COUNT(*) FROM investment_history WHERE deleted = 0"
            " AND seq IN (SELECT MAX(seq) FROM investment_history GROUP BY id_investment)",
            "unitvalues_backfilled": "SELECT COUNT(*) FROM investment_backfill WHERE done_at IS NOT NULL",
        }
        with self._conn() as db:
            return {name: db.execute(sql).fetchone()[0] for name, sql in queries.items()}

    def set_aside(self) -> dict[str, int]:
        """Connections, accounts and transactions of other Powens users: kept in the file, never served (#54)."""
        with self._conn() as db:
            return _set_aside(db)

    # --- investments from the Powens API (after a sync webhook)

    def replace_investments(
        self, investments: list[dict[str, Any]], *, account: int | None = None, connection: int | None = None
    ) -> None:
        """Apply the full list Powens' API returned for one account or one connection.

        Unlike a webhook list, this one is the whole portfolio: a stored position it does not hold is gone
        (a `deleted` history row; it stays in the current state, served as deleted). Only enabled accounts we
        know are touched.
        Every item must have an integer id and be attributable to an account, else `UnusableList` and nothing
        is applied: an item filed nowhere would make its position look gone. In an account's list a missing
        `id_account` is that account; any other account there, or no integer `id_account` in a connection's
        list, is refused.
        """
        by_account: dict[int, list[dict[str, Any]]] = {}
        for inv in investments:
            if not isinstance(inv, dict) or type(inv.get("id")) is not int:
                raise UnusableList("a listed position has no usable id")
            acc_id = inv.get("id_account", account)
            if type(acc_id) is not int or (account is not None and acc_id != account):
                raise UnusableList("a listed position has no usable id_account")
            by_account.setdefault(acc_id, []).append(inv)
        with self._conn() as db:
            if account is not None:
                scope = db.execute("SELECT id FROM accounts WHERE id = ? AND disabled = 0", (account,))
            else:
                scope = db.execute(
                    "SELECT id FROM accounts WHERE id_connection = ? AND disabled = 0 ORDER BY id", (connection,)
                )
            for (acc_id,) in scope.fetchall():
                listed = by_account.get(acc_id, [])
                for inv in listed:
                    _upsert_investment(db, inv, acc_id)
                keep = {inv["id"] for inv in listed}
                stored = db.execute("SELECT id FROM investments WHERE id_account = ? ORDER BY id", (acc_id,))
                for (inv_id,) in stored.fetchall():
                    if inv_id not in keep:
                        _record_gone(db, inv_id)
                # pockets follow their position (#25): those of one that left, or that Powens dates deleted, go
                extras.drop_orphan_pockets(db, acc_id, sorted(inv["id"] for inv in listed if not inv.get("deleted")))

    def pending_unitvalues(self) -> list[int]:
        """Live positions whose Powens unit-value history is still to pull: never tried first, then the one
        tried longest ago, so that positions that keep failing cannot keep the others waiting."""
        with self._conn() as db:
            got = db.execute(
                "SELECT h.id_investment FROM investment_history h"
                " LEFT JOIN investment_backfill b ON b.id_investment = h.id_investment"
                " WHERE h.deleted = 0 AND b.done_at IS NULL AND h.id_account NOT IN (SELECT id FROM other_accounts)"
                " AND h.seq IN (SELECT MAX(seq) FROM investment_history GROUP BY id_investment)"
                " ORDER BY COALESCE(b.attempt, 0), h.id_investment"
            ).fetchall()
        return [r[0] for r in got]

    def unitvalues_attempted(self, inv_id: int) -> None:
        """Note that the position's unit-value history is being asked for (moves it to the end of the retries)."""
        with self._conn() as db:
            db.execute(
                "INSERT INTO investment_backfill (id_investment, attempt)"
                " VALUES (?, (SELECT COALESCE(MAX(attempt), 0) + 1 FROM investment_backfill))"
                " ON CONFLICT (id_investment) DO UPDATE SET attempt = excluded.attempt",
                (inv_id,),
            )

    def save_unitvalues(self, inv_id: int, values: list[dict[str, Any]]) -> None:
        """Store a position's unit-value history and mark it pulled (entries without a date are skipped)."""
        with self._conn() as db:
            for v in values:
                if isinstance(v, dict) and isinstance(v.get("vdate"), str):
                    db.execute(
                        "INSERT OR REPLACE INTO investment_unitvalues (id_investment, vdate, unitvalue)"
                        " VALUES (?, ?, ?)",
                        (inv_id, v["vdate"], _num(v.get("unitvalue"))),
                    )
            db.execute(
                "INSERT INTO investment_backfill (id_investment, attempt, done_at) VALUES (?, 0, ?)"
                " ON CONFLICT (id_investment) DO UPDATE SET done_at = excluded.done_at",
                (inv_id, _now()),
            )

    # --- the phone's edits (#11)

    def apply_edits(self, edits: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Apply in order; each edit has a valid "id" (checked by the caller). One result per edit."""
        results = []
        with self._conn() as db:
            for e in edits:
                digest = hashlib.sha256(json.dumps(e, sort_keys=True).encode()).hexdigest()
                seen = db.execute("SELECT digest FROM applied_edits WHERE id = ?", (e["id"],)).fetchone()
                if seen:
                    if seen["digest"] == digest:
                        results.append({"id": e["id"], "status": "duplicate"})
                    else:
                        results.append(
                            {"id": e["id"], "status": "rejected", "reason": "id already used for another edit"}
                        )
                    continue
                reason = _edit_error(db, e)
                if reason:
                    refusal = reason if isinstance(reason, dict) else {"reason": reason}
                    results.append({"id": e["id"], "status": "rejected"} | refusal)
                    continue
                notes = _apply_edit(db, e)
                db.execute(
                    "INSERT INTO applied_edits (id, digest, applied_at) VALUES (?, ?, ?)", (e["id"], digest, _now())
                )
                results.append({"id": e["id"], "status": "applied"} | ({"notes": notes} if notes else {}))
        return results

    def user_data(self, after: int, limit: int) -> dict[str, Any]:
        """Current values changed after `after`, oldest change first; same cursor contract as balance_history."""
        with self._conn() as db:
            latest = db.execute("SELECT COALESCE(MAX(seq), 0) FROM user_data").fetchone()[0]
            got = db.execute(
                "SELECT seq, kind, item, field, value, source, updated_at FROM user_data"
                " WHERE seq > ?"
                " AND NOT (kind = 'account' AND CAST(item AS INTEGER) IN (SELECT id FROM other_accounts))"
                " AND NOT (kind = 'transaction' AND CAST(item AS INTEGER) IN"
                " (SELECT id FROM transactions WHERE id_account IN (SELECT id FROM other_accounts)))"
                " ORDER BY seq LIMIT ?",
                (after, limit + 1),
            ).fetchall()
        rows = [dict(r) | {"item": json.loads(r["item"]), "value": _loads(r["value"])} for r in got[:limit]]
        return {"rows": rows, "next": rows[-1]["seq"] if rows else after, "more": len(got) > limit, "latest": latest}

    def user_data_history(self, after: int, limit: int) -> dict[str, Any]:
        """Every change of every edited field (the trace), oldest first; same cursor contract."""
        with self._conn() as db:
            latest = db.execute("SELECT COALESCE(MAX(id), 0) FROM edit_log").fetchone()[0]
            got = db.execute(
                "SELECT id AS seq, kind, item, field, new_value, actor, made_at, applied_at FROM edit_log"
                " WHERE id > ?"
                " AND NOT (kind = 'account' AND CAST(item AS INTEGER) IN (SELECT id FROM other_accounts))"
                " AND NOT (kind = 'transaction' AND CAST(item AS INTEGER) IN"
                " (SELECT id FROM transactions WHERE id_account IN (SELECT id FROM other_accounts)))"
                " ORDER BY id LIMIT ?",
                (after, limit + 1),
            ).fetchall()
        rows = []
        for r in got[:limit]:
            row = dict(r) | {"item": json.loads(r["item"]), "value": _loads(r["new_value"])}
            del row["new_value"]
            rows.append(row)
        return {"rows": rows, "next": rows[-1]["seq"] if rows else after, "more": len(got) > limit, "latest": latest}

    def edit_log(self) -> list[dict[str, Any]]:
        with self._conn() as db:
            got = db.execute(
                "SELECT edit_id, kind, item, field, old_value, new_value, old_source, source, actor, made_at,"
                " applied_at FROM edit_log ORDER BY id"
            ).fetchall()
        return [
            dict(r)
            | {"item": json.loads(r["item"]), "old_value": _loads(r["old_value"]), "new_value": _loads(r["new_value"])}
            for r in got
        ]

    def summary(self) -> dict[str, Any]:
        with self._conn() as db:
            totals = db.execute(
                "SELECT currency, SUM(balance) AS total, COUNT(*) AS accounts FROM accounts"
                " WHERE disabled = 0 AND id NOT IN (SELECT id FROM other_accounts) GROUP BY currency"
            ).fetchall()
            last = db.execute("SELECT MAX(received_at) FROM events").fetchone()[0]
            oldest = db.execute(
                "SELECT MIN(f.date) FROM transaction_feed f JOIN accounts a ON a.id = f.id_account"
                " WHERE f.deleted = 0 AND a.disabled = 0 AND f.date IS NOT NULL"
                " AND a.id NOT IN (SELECT id FROM other_accounts)"
            ).fetchone()[0]
        return {
            "net_worth": {r["currency"] or "?": round(r["total"] or 0, 2) for r in totals},
            "accounts": sum(r["accounts"] for r in totals),
            "last_webhook_at": last,
            "oldest_transaction_date": oldest,
        }


def _feed_put(db: sqlite3.Connection, tid: int) -> None:
    """Move a stored transaction to the end of the feed, unless the feed already holds it unchanged."""
    got = db.execute("SELECT id_account, date, value, wording, raw FROM transactions WHERE id = ?", (tid,)).fetchone()
    if got is None:
        return
    raw = _loads(got["raw"]) or {}
    raw = raw if isinstance(raw, dict) else {}
    kind = raw.get("type")
    row = (got["id_account"], got["date"], got["value"], got["wording"], kind if isinstance(kind, str) else None)
    row = (*row, 1 if raw.get("coming") is True else 0)
    seen = db.execute(
        "SELECT id_account, date, value, wording, type, coming, deleted FROM transaction_feed WHERE id = ?", (tid,)
    ).fetchone()
    if seen is not None and tuple(seen) == (*row, 0):
        return
    db.execute(
        "INSERT OR REPLACE INTO transaction_feed (id, id_account, date, value, wording, type, coming, deleted)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
        (tid, *row),
    )


def _settle(db: sqlite3.Connection, tid: int) -> None:
    """A stored transaction enters the feed, or, if its raw payload says Powens removed it, leaves the store."""
    got = db.execute("SELECT raw FROM transactions WHERE id = ?", (tid,)).fetchone()
    raw = _loads(got["raw"]) if got is not None else None
    if isinstance(raw, dict) and raw.get("deleted"):
        _delete_transaction(db, tid)
    else:
        _feed_put(db, tid)


def _delete_transaction(db: sqlite3.Connection, tid: int) -> None:
    """Powens removed one transaction from the bank (#34): drop it, tombstone it once if the feed shows it live."""
    live = db.execute("SELECT id_account FROM transaction_feed WHERE id = ? AND deleted = 0", (tid,)).fetchone()
    db.execute("DELETE FROM transactions WHERE id = ?", (tid,))
    if live is not None:  # the phone only holds what the feed showed live
        db.execute("INSERT OR REPLACE INTO transaction_feed (id, id_account, deleted) VALUES (?, ?, 1)", (tid, live[0]))


def _delete_transactions(db: sqlite3.Connection, acc_id: int) -> None:
    """Delete an account's transactions, each leaving a tombstone in the feed."""
    for (tid,) in db.execute(
        "SELECT id FROM transactions WHERE id_account = ? ORDER BY date, id", (acc_id,)
    ).fetchall():
        db.execute("INSERT OR REPLACE INTO transaction_feed (id, id_account, deleted) VALUES (?, ?, 1)", (tid, acc_id))
    db.execute("DELETE FROM transactions WHERE id_account = ?", (acc_id,))


def _record_balance(db: sqlite3.Connection, acc_id: int, *, disabled: bool | None = None) -> None:
    """Append an observation of the account if it differs from the last one."""
    acc = db.execute("SELECT balance, currency, type, disabled FROM accounts WHERE id = ?", (acc_id,)).fetchone()
    if acc is None:
        return
    obs = (acc["balance"], acc["currency"], acc["type"], int(acc["disabled"] if disabled is None else disabled))
    last = db.execute(
        "SELECT balance, currency, type, disabled FROM balance_history WHERE id_account = ? ORDER BY seq DESC LIMIT 1",
        (acc_id,),
    ).fetchone()
    if last is not None and tuple(last) == obs:
        return
    db.execute(
        "INSERT INTO balance_history (id_account, observed_at, balance, currency, type, disabled)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (acc_id, _now(), *obs),
    )


def _raw_object(raw: str) -> dict[str, Any]:
    try:
        obj = json.loads(raw)
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}


def _num(value: Any) -> float | None:
    """A Powens decimal as SQLite will store it, so that an unchanged value compares equal to its stored row."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _raw_fields(inv: dict[str, Any]) -> dict[str, Any]:
    """Fields of a Powens investment object that the `investments` table keeps only in `raw`."""
    details = inv.get("details")
    return {
        "asset_category": details.get("asset_category") if isinstance(details, dict) else None,
        "unitprice": inv.get("unitprice"),
        "vdate": inv.get("vdate"),
        # Powens: deletion date, null if still present; served as a flag
        "deleted": bool(inv.get("deleted")),
    }


def _stored_position(row: sqlite3.Row) -> dict[str, Any]:
    """A row of `investments` as the Powens object it came from (the columns win over `raw`)."""
    columns = {k: row[k] for k in ("id", "label", "code", "quantity", "unitvalue", "valuation")}
    return _raw_object(row["raw"]) | columns


def _last_observation(db: sqlite3.Connection, inv_id: int) -> sqlite3.Row | None:
    return db.execute(
        "SELECT * FROM investment_history WHERE id_investment = ? ORDER BY seq DESC LIMIT 1", (inv_id,)
    ).fetchone()


def _record_position(db: sqlite3.Connection, inv: dict[str, Any], id_account: int) -> None:
    """Append an observation of the position if a tracked value differs from its last one."""
    acc = db.execute("SELECT currency FROM accounts WHERE id = ?", (id_account,)).fetchone()
    extra = _raw_fields(inv)
    obs = {
        "id_investment": inv["id"],
        "id_account": id_account,
        "observed_at": _now(),
        "vdate": extra["vdate"],
        "code": inv.get("code"),
        "label": inv.get("label"),
        "quantity": _num(inv.get("quantity")),
        "unitprice": _num(extra["unitprice"]),
        "unitvalue": _num(inv.get("unitvalue")),
        "valuation": _num(inv.get("valuation")),
        # valuation and unit values are in the account's currency (Powens: original_* hold the foreign one)
        "currency": acc["currency"] if acc else None,
        "asset_category": extra["asset_category"],
        "deleted": int(extra["deleted"]),
    }
    last = _last_observation(db, inv["id"])
    if last is None or any(last[k] != obs[k] for k in _TRACKED):
        db.execute(_HISTORY_INSERT, obs)


def _record_gone(db: sqlite3.Connection, inv_id: int) -> None:
    """Append a `deleted` copy of the position's last observation, unless it already is one."""
    last = _last_observation(db, inv_id)
    if last is not None and not last["deleted"]:
        db.execute(_HISTORY_INSERT, dict(last) | {"observed_at": _now(), "deleted": 1})


def _account_investments_gone(db: sqlite3.Connection, acc_id: int) -> None:
    """The account is disabled or deleted: its positions are gone, their history says so (the rows stay)."""
    for (inv_id,) in db.execute("SELECT id FROM investments WHERE id_account = ? ORDER BY id", (acc_id,)).fetchall():
        _record_gone(db, inv_id)


def _upsert_investment(db: sqlite3.Connection, inv: dict[str, Any], id_account: int) -> None:
    db.execute(
        "INSERT OR REPLACE INTO investments"
        " (id, id_account, label, code, quantity, unitvalue, valuation, diff, raw)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            inv["id"],
            id_account,
            inv.get("label"),
            inv.get("code"),
            inv.get("quantity"),
            inv.get("unitvalue"),
            inv.get("valuation"),
            inv.get("diff"),
            json.dumps(inv),
        ),
    )
    _record_position(db, inv, id_account)


# --- the phone's edits (#11): kind -> field -> value check; the item must exist in the kind's table

OWNERS = ("me", "partner", "joint")
ITEM_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
CURRENCY_RE = re.compile(r"[A-Z]{3}")
MAX_AMOUNT = 10**12


def _is_number(v: Any) -> bool:
    """int of any size (range checked by the caller) or finite float; math.isfinite would overflow on a huge int."""
    if isinstance(v, bool):
        return False
    return isinstance(v, int) or (isinstance(v, float) and math.isfinite(v))


def _label_ok(v: Any) -> bool:
    """1 to 100 characters as stored, at least one visible (not a space, control or format character)."""
    return isinstance(v, str) and 1 <= len(v) <= 100 and any(unicodedata.category(c)[0] not in ("Z", "C") for c in v)


def _day(v: Any) -> date | None:
    if not isinstance(v, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        return None
    try:
        return date.fromisoformat(v)
    except ValueError:
        return None


def _keys_error(v: Any, required: set[str], optional: frozenset[str] = frozenset()) -> str | None:
    if not isinstance(v, dict):
        return "bad value"
    if set(v) - required - optional:
        return "unknown key"
    if required - set(v):
        return "missing key"
    return None


def _assignment_error(v: dict[str, Any]) -> str | None:
    """Owner and share together (#4, rule 2): me -> 100, partner -> 0, joint -> strictly between."""
    owner, share = v["owner"], v["share"]
    if owner not in OWNERS or not _is_number(share) or not 0 <= share <= 100:
        return "bad value"
    if (
        (owner == "me" and share != 100)
        or (owner == "partner" and share != 0)
        or (owner == "joint" and not 0 < share < 100)
    ):
        return "share does not match owner"
    return None


def _account_assignment(v: Any) -> str | None:
    return _keys_error(v, {"owner", "share"}) or _assignment_error(v)


# #71: the credit type the user sets on a credit account, over Powens' `loan.type` (README › Loans and pockets): the
# phone reads it to tell a mortgage from other credits; the backend computes nothing from it. `other` = a credit that
# is not a mortgage and not one of the two Powens kinds; Powens' generic `loan` is not offered (it decides nothing).
LOAN_TYPES = ("mortgage", "consumercredit", "revolvingcredit", "other")
# Powens BankAccountType values of a credit ("Bank accounts" › BankAccountType: `loan` "Loan.", `consumercredit`
# "Consumer credit account or personal loan.", `revolvingcredit` "Revolving credit account / line of credit")
CREDIT_ACCOUNT_TYPES = ("loan", "consumercredit", "revolvingcredit")


def _account_loan_type(v: Any) -> str | None:
    return None if isinstance(v, str) and v in LOAN_TYPES else "bad value"


def _account_error(db: sqlite3.Connection, e: dict[str, Any]) -> Refusal | None:
    """A credit type only on a credit account; a `clear` is always accepted."""
    if e["field"] != "loan_type" or e["op"] != "set":
        return None
    return None if _is_credit(db, e["item"]) else "not a credit"


def _is_credit(db: sqlite3.Connection, account: int) -> bool:
    row = db.execute("SELECT type FROM accounts WHERE id = ?", (account,)).fetchone()
    return row is not None and row[0] in CREDIT_ACCOUNT_TYPES


MANUAL_KEYS = {"type", "label", "currency", "value", "owner", "share", "as_of"}
MORTGAGE_KEYS = {"rate", "monthly_payment", "end_date"}


def _manual_data(v: Any) -> str | None:
    """A manual item, always whole (#9)."""
    if err := _keys_error(v, MANUAL_KEYS, frozenset({"mortgage"})):
        return err
    as_of = _day(v["as_of"])
    if (
        v["type"] not in ("asset", "liability")
        or not _label_ok(v["label"])
        or not isinstance(v["currency"], str)
        or not CURRENCY_RE.fullmatch(v["currency"])
        or not _is_number(v["value"])
        or not 0 <= v["value"] <= MAX_AMOUNT
        or as_of is None
        or as_of > datetime.now(UTC).date() + MAX_CLOCK_AHEAD
    ):
        return "bad value"
    if err := _assignment_error(v):
        return err
    if "mortgage" in v:
        if v["type"] != "liability":
            return "mortgage only on a liability"
        m = v["mortgage"]
        if err := _keys_error(m, MORTGAGE_KEYS):
            return err
        end = _day(m["end_date"])
        if (
            not _is_number(m["rate"])
            or not 0 <= m["rate"] <= 100
            or not _is_number(m["monthly_payment"])
            or not 0 < m["monthly_payment"] <= MAX_AMOUNT
            or end is None
            or end <= as_of
        ):
            return "bad value"
    return None


# --- owner assignment rules (#4): criteria on an account -> owner and share. An incoherent rule is never accepted
# (`backend.rules`, app repository docs/DECISIONS.md); no order between rules, an overlap is refused, not resolved.

RULE_CRITERIA = frozenset({"connector", "iban", "name"})
IBAN_RE = re.compile(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{1,30}")
Criteria = tuple[str | None, str | None, str | None]  # connector, IBAN, name: None when the rule does not use it
Outcome = tuple[str, int | float]  # owner, share


def _iban(v: str | None) -> str | None:
    """As compared: no whitespace, upper case."""
    return "".join(v.split()).upper() if isinstance(v, str) else None


def _criteria(match: dict[str, str]) -> Criteria:
    """A rule's criteria as compared: connector as is, IBAN normalised, name without case or outer spaces."""
    name = match.get("name")
    return (match.get("connector"), _iban(match.get("iban")), None if name is None else name.strip().casefold())


def _rule_data(v: Any) -> str | None:
    """A rule, always whole: {match: {connector?, iban?, name?}, owner, share}. Checks that need no other rule."""
    if err := _keys_error(v, {"match", "owner", "share"}):
        return err
    match = v["match"]
    if not isinstance(match, dict):
        return "bad value"
    if set(match) - RULE_CRITERIA:
        return "unknown key"
    if any(not isinstance(x, str) or len(x) > 100 for x in match.values()):
        return "bad value"
    if err := _assignment_error(v):
        return err
    connector, iban, name = _criteria(match)
    # no criterion, or one that every account satisfies (an account name always contains the empty string)
    if not match or name == "":
        return "rule matches every account"
    if connector == "" or (iban is not None and not IBAN_RE.fullmatch(iban)):
        return "bad value"
    return None


def _rules(db: sqlite3.Connection) -> dict[str, tuple[Criteria, Outcome]]:
    """The rules in force, by id (sorted: a refusal names the same rule on every run)."""
    got = db.execute("SELECT item, value FROM user_data WHERE kind = 'rule' AND field = 'data' AND value IS NOT NULL")
    rules = {}
    for r in got.fetchall():
        v = json.loads(r["value"])
        rules[json.loads(r["item"])] = (_criteria(v["match"]), (v["owner"], v["share"]))
    return dict(sorted(rules.items()))


def _rule_accounts(db: sqlite3.Connection, only: list[int] | None = None) -> list[sqlite3.Row]:
    """What a rule can look at, per account (all of them, or `only` these ids), by id."""
    sql = (
        "SELECT a.id, a.name, a.iban, c.connector FROM accounts a LEFT JOIN connections c ON c.id = a.id_connection"
        " WHERE a.id NOT IN (SELECT id FROM other_accounts)"
    )
    if only is None:
        return db.execute(sql + " ORDER BY a.id").fetchall()
    rows = [db.execute(sql + " AND a.id = ?", (i,)).fetchone() for i in sorted(set(only))]
    return [r for r in rows if r is not None]


def _rule_matches(criteria: Criteria, acc: sqlite3.Row) -> bool:
    """Every criterion the rule uses must hold: connector equal, IBAN equal, name contained (case ignored)."""
    connector, iban, name = criteria
    return (
        (connector is None or connector == acc["connector"])
        and (iban is None or iban == _iban(acc["iban"]))
        and (name is None or name in (acc["name"] or "").casefold())
    )


def _rule_error(db: sqlite3.Connection, item: str, v: dict[str, Any]) -> str | None:
    """Checks against the host's state: connector known, no other rule with another outcome on the same criteria
    or on a current account. The rule being rewritten (same id) is not compared with itself."""
    criteria, outcome = _criteria(v["match"]), (v["owner"], v["share"])
    connector = criteria[0]
    if (
        connector is not None
        and not db.execute(
            "SELECT 1 FROM connections WHERE connector = ? AND id NOT IN (SELECT id FROM other_connections)",
            (connector,),
        ).fetchone()
    ):
        return "unknown connector"
    others = {rid: r for rid, r in _rules(db).items() if rid != item and r[1] != outcome}
    for rid, (other, _) in others.items():
        if other == criteria:
            return f"conflicts with rule {rid}"
    for acc in _rule_accounts(db):
        if _rule_matches(criteria, acc):
            for rid, (other, _) in others.items():
                if _rule_matches(other, acc):
                    return f"overlaps rule {rid} on account {acc['id']}"
    return None


def _assign_by_rules(db: sqlite3.Connection, only: list[int] | None = None, edit_id: str | None = None) -> None:
    """Give each account (all, or `only` these ids) the outcome of the rules that match it, unless it is pinned from
    the iPhone. Matched by no rule, or by rules with different outcomes (an overlap that appeared after the rules
    were accepted, e.g. a renamed account): left unassigned, never a guess."""
    rules = _rules(db)
    for acc in _rule_accounts(db, only):
        key = ("account", json.dumps(acc["id"]), "assignment")
        old = db.execute("SELECT source FROM user_data WHERE kind = ? AND item = ? AND field = ?", key).fetchone()
        if old is not None and old["source"] == "iphone":
            continue
        outcomes = {outcome for criteria, outcome in rules.values() if _rule_matches(criteria, acc)}
        if len(outcomes) == 1:
            owner, share = next(iter(outcomes))
            _write(db, key, json.dumps({"owner": owner, "share": share}), "rule", "rule", edit_id, _now())
        else:
            _write(db, key, None, None, "rule", edit_id, _now())


def _rule_notes(db: sqlite3.Connection, v: dict[str, Any]) -> list[str]:
    """What the phone is told about an accepted rule: it matches nothing yet, or pins keep it off some accounts."""
    matched = [acc["id"] for acc in _rule_accounts(db) if _rule_matches(_criteria(v["match"]), acc)]
    if not matched:
        return ["matches 0 accounts"]
    got = db.execute(
        "SELECT item FROM user_data WHERE kind = 'account' AND field = 'assignment' AND source = 'iphone'"
    ).fetchall()
    pinned = len({json.loads(r["item"]) for r in got} & set(matched))
    return [f"{pinned} account{'s' if pinned > 1 else ''} pinned, not changed"] if pinned else []


# --- categories, the manual category of a transaction, budgets (#5 lot 1). Stored and served, never computed
# (`budget.compute`, `category.model`, `budget.model`, app repository docs/DECISIONS.md): the phone does the sums.

CATEGORY_KINDS = ("spending", "income")
Refusal = str | dict[str, Any]  # a reason, or {"reason": ..., and what the phone needs to act on it}


def _client_id(v: Any) -> bool:
    return isinstance(v, str) and ITEM_ID_RE.fullmatch(v) is not None


def _category_data(v: Any) -> str | None:
    """A category, always whole: `{label, kind, parent?}`; `parent` is absent on a top-level category."""
    if err := _keys_error(v, {"label", "kind"}, frozenset({"parent"})):
        return err
    if not _label_ok(v["label"]) or not isinstance(v["kind"], str) or v["kind"] not in CATEGORY_KINDS:
        return "bad value"
    if "parent" in v and not _client_id(v["parent"]):
        return "bad value"
    return None


def _transaction_category(v: Any) -> str | None:
    return None if _client_id(v) else "bad value"


def _budget_data(v: Any) -> str | None:
    """A standing monthly amount for a category, always whole; its past amounts are the trace (edit_log)."""
    if err := _keys_error(v, {"amount", "currency", "rollover"}):
        return err
    if (
        not _is_number(v["amount"])
        or not 0 <= v["amount"] <= MAX_AMOUNT
        or not isinstance(v["currency"], str)
        or not CURRENCY_RE.fullmatch(v["currency"])
        or not isinstance(v["rollover"], bool)
    ):
        return "bad value"
    return None


def _categories(db: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """The categories that exist (set and not deleted), by id."""
    got = db.execute(
        "SELECT item, value FROM user_data WHERE kind = 'category' AND field = 'data' AND value IS NOT NULL"
    ).fetchall()
    return {json.loads(r["item"]): json.loads(r["value"]) for r in got}


def _category_use(db: sqlite3.Connection, item: str) -> dict[str, int]:
    """What still refers to a category. A transaction the bank removed is not counted: the phone can no longer
    edit it, so it would block the deletion for ever (its pin is dropped with the category, `_apply_edit`)."""
    transactions = db.execute(
        "SELECT COUNT(*) FROM user_data u JOIN transactions t ON t.id = CAST(u.item AS INTEGER)"
        " WHERE u.kind = 'transaction' AND u.field = 'category' AND u.value = ?",
        (json.dumps(item),),
    ).fetchone()[0]
    budgets = db.execute(
        "SELECT COUNT(*) FROM user_data WHERE kind = 'budget' AND field = 'data' AND item = ? AND value IS NOT NULL",
        (json.dumps(item),),
    ).fetchone()[0]
    children = sum(1 for c in _categories(db).values() if c.get("parent") == item)
    rules = sum(1 for r in _category_rules(db).values() if r["actions"].get("category") == item)
    return {"transactions": transactions, "children": children, "budgets": budgets, "rules": rules}


def _category_error(db: sqlite3.Connection, e: dict[str, Any]) -> Refusal | None:
    """Two levels at most, and no deletion while in use (`category.model`)."""
    item = e["item"]
    if e["op"] == "clear":
        use = _category_use(db, item)
        return {"reason": "category in use", "in_use": use} if any(use.values()) else None
    parent = e["value"].get("parent")
    if parent is None:
        return None
    if parent == item:
        return "parent is the category itself"
    categories = _categories(db)
    if parent not in categories:
        return "unknown parent"
    if "parent" in categories[parent]:
        return "parent is itself a child"
    if any(c.get("parent") == item for c in categories.values()):
        return "more than two levels"
    return None


def _transaction_error(db: sqlite3.Connection, e: dict[str, Any]) -> Refusal | None:
    return "unknown category" if e["op"] == "set" and e["value"] not in _categories(db) else None


def _budget_error(db: sqlite3.Connection, e: dict[str, Any]) -> Refusal | None:
    return "unknown category" if e["op"] == "set" and e["item"] not in _categories(db) else None


# --- category rules (#5 lot 2): conditions on a transaction -> actions, in an order set by the user, first match wins
# (`category.rules`). Stored and served only (`budget.compute`): the phone applies them, nothing is matched here.
# Kind `category_rule`, not `rule`: `rule.data` is the owner rule (#4), which the backend runs on accounts.

# no `payee` condition until a payee exists in what the backend serves (the feed carries `wording` only)
RULE_CONDITIONS = frozenset({"description", "amount", "account", "owner"})
RULE_ACTIONS = frozenset({"category", "payee", "tags", "transfer", "out_of_spending"})
AMOUNT_BOUNDS = frozenset({"over", "under"})
MAX_TAGS = 20
# the order key of a rule: compared as ASCII strings (digits < A-Z < a-z), so a rule moves between two others by
# taking a key between theirs, in one edit that touches no other rule
POSITION_RE = re.compile(r"[0-9A-Za-z]{1,64}")
MAX_REGEX = 200


def _description_condition(v: Any) -> str | None:
    """A text (contains, ignoring case and accents) or `{text, regex?}`; with `regex: true` the text must compile."""
    if isinstance(v, str):
        return None if _label_ok(v) else "bad value"
    if err := _keys_error(v, {"text"}, frozenset({"regex"})):
        return err
    regex = v.get("regex", False)
    if not isinstance(regex, bool):
        return "bad value"
    text = v["text"]
    if not regex:
        return None if _label_ok(text) else "bad value"
    if not isinstance(text, str) or not 1 <= len(text) <= MAX_REGEX or not text.strip():
        return "bad value"
    try:
        re.compile(text)
    except (re.error, RecursionError, OverflowError):
        return "bad value"
    return None


def _amount_condition(v: Any) -> str | None:
    """`{over?, under?}`, at least one, both inclusive and signed; with both, `over <= under` (equal: exactly X)."""
    if not isinstance(v, dict) or not v:
        return "bad value"
    if set(v) - AMOUNT_BOUNDS:
        return "unknown key"
    if any(not _is_number(x) or not -MAX_AMOUNT <= x <= MAX_AMOUNT for x in v.values()):
        return "bad value"
    return "bad value" if len(v) == 2 and v["over"] > v["under"] else None


def _match_error(match: Any) -> str | None:
    if not isinstance(match, dict):
        return "bad value"
    if set(match) - RULE_CONDITIONS:
        return "unknown key"
    if not match:
        return "no condition"
    if "description" in match and (err := _description_condition(match["description"])):
        return err
    if "amount" in match and (err := _amount_condition(match["amount"])):
        return err
    # a JSON true is not an account id; whether the account exists is checked against the state
    if "account" in match and (isinstance(match["account"], bool) or not isinstance(match["account"], int)):
        return "bad value"
    if "owner" in match and (not isinstance(match["owner"], str) or match["owner"] not in OWNERS):
        return "bad value"
    return None


def _actions_error(actions: Any) -> str | None:
    if not isinstance(actions, dict):
        return "bad value"
    if set(actions) - RULE_ACTIONS:
        return "unknown key"
    if not actions:
        return "no action"
    if "category" in actions and not _client_id(actions["category"]):
        return "bad value"
    if "payee" in actions and not _label_ok(actions["payee"]):
        return "bad value"
    if "tags" in actions:
        tags = actions["tags"]
        if not isinstance(tags, list) or not 1 <= len(tags) <= MAX_TAGS or not all(_label_ok(t) for t in tags):
            return "bad value"
        if len(set(tags)) != len(tags):
            return "bad value"
    # a flag is present and true, or absent: `false` has no meaning yet
    if any(k in actions and actions[k] is not True for k in ("transfer", "out_of_spending")):
        return "bad value"
    return None


def _category_rule_data(v: Any) -> str | None:
    """A category rule, always whole: `{match, actions, position}`. Checks that need no state."""
    if err := _keys_error(v, {"match", "actions", "position"}):
        return err
    if err := _match_error(v["match"]) or _actions_error(v["actions"]):
        return err
    if not isinstance(v["position"], str) or not POSITION_RE.fullmatch(v["position"]):
        return "bad value"
    return None


def _category_rules(db: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """The category rules in force, by id (sorted: a refusal names the same rule on every run)."""
    got = db.execute(
        "SELECT item, value FROM user_data WHERE kind = 'category_rule' AND field = 'data' AND value IS NOT NULL"
    ).fetchall()
    return dict(sorted((json.loads(r["item"]), json.loads(r["value"])) for r in got))


def _category_rule_error(db: sqlite3.Connection, e: dict[str, Any]) -> Refusal | None:
    """Against the host's state (`category.rules`): the category and the account exist, and no other rule holds the
    position, so that the order is never a guess. The rule being rewritten (same id) is not compared with itself."""
    if e["op"] == "clear":
        return None
    v = e["value"]
    category = v["actions"].get("category")
    if category is not None and category not in _categories(db):
        return "unknown category"
    if "account" in v["match"] and not ITEM_EXISTS["account"](db, v["match"]["account"]):
        return "unknown account"
    for rid, other in _category_rules(db).items():
        if rid != e["item"] and other["position"] == v["position"]:
            return f"position taken by rule {rid}"
    return None


# --- properties (#72): what the user says of a real-estate property and the credits set against it. Stored and served,
# never computed on (`realestate.*`, app repository docs/DECISIONS.md): worth, equity and price per m² are the phone's.

PROPERTY_KEYS = {"label", "currency", "purchase_value", "credits"}
PROPERTY_OPTIONAL = frozenset({"market_value", "surface_m2", "share", "credits_share"})
MAX_SURFACE = 10**6  # m²: a bound against a slip of the keyboard
MAX_PROPERTY_CREDITS = 50


def _property_data(v: Any) -> str | None:
    """A property, always whole; an optional key is absent when unknown, never null. Checks that need no state."""
    if err := _keys_error(v, PROPERTY_KEYS, PROPERTY_OPTIONAL):
        return err
    credits = v["credits"]
    if (
        not _label_ok(v["label"])
        or not isinstance(v["currency"], str)
        or not CURRENCY_RE.fullmatch(v["currency"])
        or any(k in v and not _amount_ok(v[k]) for k in ("purchase_value", "market_value"))
        or ("surface_m2" in v and not (_is_number(v["surface_m2"]) and 0 < v["surface_m2"] <= MAX_SURFACE))
        or any(k in v and not (_is_number(v[k]) and 1 <= v[k] <= 100) for k in ("share", "credits_share"))
        or not isinstance(credits, list)
        or len(credits) > MAX_PROPERTY_CREDITS
        or not all(_sqlite_id(c) for c in credits)
        or len(set(credits)) != len(credits)
    ):
        return "bad value"
    return None


def _amount_ok(v: Any) -> bool:
    return _is_number(v) and 0 <= v <= MAX_AMOUNT


def _property_error(db: sqlite3.Connection, e: dict[str, Any]) -> Refusal | None:
    """Each credit exists, is a credit, and is on no other property. The refusal names the credit. A `clear` is always
    accepted: the credits of a deleted property are free."""
    if e["op"] == "clear":
        return None
    got = db.execute(
        "SELECT item, value FROM user_data WHERE kind = 'property' AND field = 'data' AND value IS NOT NULL"
    ).fetchall()
    holder = {c: json.loads(r["item"]) for r in got for c in json.loads(r["value"])["credits"]}
    for credit in e["value"]["credits"]:
        if not ITEM_EXISTS["account"](db, credit):
            return {"reason": "unknown account", "credit": credit}
        if not _is_credit(db, credit):
            return {"reason": "not a credit", "credit": credit}
        if holder.get(credit, e["item"]) != e["item"]:
            return {"reason": "credit already on another property", "credit": credit, "property": holder[credit]}
    return None


def _sqlite_id(item: Any) -> bool:
    return isinstance(item, int) and not isinstance(item, bool) and item in SQLITE_INT


# kind -> field -> check (None when the value is valid, else the reason); written whole, so never incoherent
EDITABLE: dict[str, dict[str, Any]] = {
    "account": {"assignment": _account_assignment, "loan_type": _account_loan_type},
    "manual": {"data": _manual_data},
    "rule": {"data": _rule_data},
    "category": {"data": _category_data},
    "transaction": {"category": _transaction_category},
    "budget": {"data": _budget_data},
    "category_rule": {"data": _category_rule_data},
    "property": {"data": _property_data},
}
# kind -> check of an otherwise valid edit against the host's state (None, or the refusal)
STATE_CHECK: dict[str, Any] = {
    "account": _account_error,
    "rule": lambda db, e: _rule_error(db, e["item"], e["value"]) if e["op"] == "set" else None,
    "category": _category_error,
    "transaction": _transaction_error,
    "budget": _budget_error,
    "category_rule": _category_rule_error,
    "property": _property_error,
}
SQLITE_INT = range(-(2**63), 2**63)
ITEM_EXISTS = {
    "account": lambda db, item: (
        _sqlite_id(item)
        and db.execute(
            "SELECT 1 FROM accounts WHERE id = ? AND id NOT IN (SELECT id FROM other_accounts)", (item,)
        ).fetchone()
        is not None
    ),
    "transaction": lambda db, item: (
        _sqlite_id(item)
        and db.execute(
            "SELECT 1 FROM transactions WHERE id = ? AND id_account NOT IN (SELECT id FROM other_accounts)", (item,)
        ).fetchone()
        is not None
    ),
    # created by the phone: any well-formed client id
    "manual": lambda db, item: _client_id(item),
    "rule": lambda db, item: _client_id(item),
    "category": lambda db, item: _client_id(item),
    # a budget is named by its category: a well-formed id here, the category itself checked on a set (STATE_CHECK)
    "budget": lambda db, item: _client_id(item),
    "category_rule": lambda db, item: _client_id(item),
    "property": lambda db, item: _client_id(item),
}


def _loads(value: str | None) -> Any:
    return None if value is None else json.loads(value)


MADE_AT_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})")
MAX_CLOCK_AHEAD = timedelta(days=1)


def _canonical(value: Any) -> Any:
    """50.0 and 50 are the same value: stored as 50, at any depth."""
    if isinstance(value, dict):
        return {k: _canonical(v) for k, v in value.items()}
    return int(value) if isinstance(value, float) and value.is_integer() else value


def _edit_error(db: sqlite3.Connection, e: dict[str, Any]) -> Refusal | None:
    op, kind, field = e.get("op"), e.get("kind"), e.get("field")
    if not isinstance(op, str) or op not in ("set", "clear"):
        return "bad op"
    check = EDITABLE.get(kind, {}).get(field) if isinstance(kind, str) and isinstance(field, str) else None
    if check is None:
        return "unknown kind or field"
    if not ITEM_EXISTS[e["kind"]](db, e.get("item")):
        return "unknown item"
    if e["op"] == "set" and (err := check(e.get("value"))):
        return err
    made = e.get("made_at")
    if not isinstance(made, str) or not MADE_AT_RE.fullmatch(made):
        return "bad made_at"
    try:
        if datetime.fromisoformat(made) > datetime.now(UTC) + MAX_CLOCK_AHEAD:
            return "bad made_at"
    except ValueError:  # e.g. month 13
        return "bad made_at"
    state_check = STATE_CHECK.get(e["kind"])
    return state_check(db, e) if state_check else None


def _apply_edit(db: sqlite3.Connection, e: dict[str, Any]) -> list[str]:
    """Write the edit, then let the rules follow (#4). Returns the notes for the phone, if any."""
    key = (e["kind"], json.dumps(e["item"]), e["field"])
    new_value = json.dumps(_canonical(e["value"])) if e["op"] == "set" else None
    new_source = "iphone" if e["op"] == "set" else None
    _write(db, key, new_value, new_source, "iphone", e["id"], e["made_at"])
    if e["kind"] == "rule":
        # a rule set, changed or removed: every account not pinned is assigned again
        _assign_by_rules(db, edit_id=e["id"])
        return _rule_notes(db, _canonical(e["value"])) if e["op"] == "set" else []
    if e["kind"] == "account" and e["field"] == "assignment" and e["op"] == "clear":
        # the owner pin is gone: the rules apply to this account again (a credit type is no concern of theirs)
        _assign_by_rules(db, [e["item"]], e["id"])
    if e["kind"] == "category" and e["op"] == "clear":
        # what is left on it are pins of transactions the bank removed (`_category_use`): dropped with it, so that
        # none names a deleted category if Powens sends the transaction again
        got = db.execute(
            "SELECT item FROM user_data WHERE kind = 'transaction' AND field = 'category' AND value = ?",
            (json.dumps(e["item"]),),
        ).fetchall()
        for row in got:
            _write(db, ("transaction", row["item"], "category"), None, None, "backend", e["id"], e["made_at"])
    return []


def _write(
    db: sqlite3.Connection,
    key: tuple[str, str, str],
    new_value: str | None,
    new_source: str | None,
    actor: str,
    edit_id: str | None,
    made_at: str,
) -> None:
    """Set the current value of (kind, item, field) and trace the change; nothing when it is already so."""
    old = db.execute("SELECT value, source FROM user_data WHERE kind = ? AND item = ? AND field = ?", key).fetchone()
    old_value, old_source = (old["value"], old["source"]) if old else (None, None)
    if (old_value, old_source) == (new_value, new_source):
        return
    now = _now()
    seq = db.execute("INSERT INTO user_data_seq DEFAULT VALUES").lastrowid
    db.execute(
        "INSERT OR REPLACE INTO user_data (kind, item, field, value, source, updated_at, seq)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (*key, new_value, new_source, now, seq),
    )
    db.execute(
        "INSERT INTO edit_log"
        " (edit_id, kind, item, field, old_value, new_value, old_source, source, actor, made_at, applied_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (edit_id, *key, old_value, new_value, old_source, new_source, actor, made_at, now),
    )


# --- event handlers (payload shapes: docs.powens.com, API reference "Connections" / "Bank accounts")


def _set_aside(db: sqlite3.Connection) -> dict[str, int]:
    """How many connections, accounts and transactions of other users the store holds and never serves."""
    return {
        "connections": db.execute(
            "SELECT COUNT(*) FROM connections WHERE id IN (SELECT id FROM other_connections)"
        ).fetchone()[0],
        "accounts": db.execute("SELECT COUNT(*) FROM accounts WHERE id IN (SELECT id FROM other_accounts)").fetchone()[
            0
        ],
        "transactions": db.execute(
            "SELECT COUNT(*) FROM transactions WHERE id_account IN (SELECT id FROM other_accounts)"
        ).fetchone()[0],
    }


def _is_id(v: Any) -> bool:
    return type(v) is int


def _other_users_event(
    db: sqlite3.Connection, current_user: Callable[[], int | None] | None, event: str, payload: dict[str, Any]
) -> int | None:
    """The Powens user (id) this webhook belongs to if it is not the configured one, else None (see
    `Store.refuse_other_user`). The event's own user comes first: top-level `id_user` (account events,
    `CONNECTION_DELETED`, checked on the host) or `user.id` (`CONNECTION_SYNCED`, `_on_connection_synced`). Only
    when it names none is the owner looked up from what is stored or remembered (`other_connections`,
    `other_accounts`). Without a configured user nothing is refused."""
    uid = current_user() if current_user else None
    if not _is_id(uid):
        return None
    user = payload.get("user")
    named = payload.get("id_user")
    if not _is_id(named) and isinstance(user, dict):
        named = user.get("id")
    conn = payload.get("connection")
    conn_id = conn.get("id") if isinstance(conn, dict) else payload.get("id_connection")
    is_account_event = event.startswith("ACCOUNT")
    if _is_id(named):
        if named == uid:
            return None
        _remember(db, named, conn_id, payload, is_account_event)
        return named
    if _is_id(conn_id) and db.execute("SELECT 1 FROM other_connections WHERE id = ?", (conn_id,)).fetchone():
        return _owner(db, "connection", conn_id)
    known = db.execute("SELECT 1 FROM other_accounts WHERE id = ?", (payload.get("id"),)).fetchone()
    if is_account_event and _is_id(payload.get("id")) and known:
        return _owner(db, "account", payload["id"])
    return None


def _remember(db: sqlite3.Connection, owner: int, conn_id: Any, payload: dict[str, Any], is_account: bool) -> None:
    """Record the ids (never a field) this refused event names as `owner`'s."""
    ids = [("connection", conn_id)]
    if is_account:
        ids.append(("account", payload.get("id")))
    conn = payload.get("connection")
    for acc in (conn.get("accounts") if isinstance(conn, dict) else None) or []:
        if isinstance(acc, dict):
            ids.append(("account", acc.get("id")))
    for kind, i in ids:
        if _is_id(i):
            db.execute("INSERT OR REPLACE INTO other_user_ids (kind, id, id_user) VALUES (?, ?, ?)", (kind, i, owner))


def _owner(db: sqlite3.Connection, kind: str, i: int) -> int:
    """Owner of a stored or remembered id. Never None here: `other_*` only hold ids with a non-null user."""
    row = db.execute("SELECT id_user FROM other_user_ids WHERE kind = ? AND id = ?", (kind, i)).fetchone()
    if row is None and kind == "connection":
        row = db.execute("SELECT id_user FROM connections WHERE id = ?", (i,)).fetchone()
    if row is None and kind == "account":
        row = db.execute(
            "SELECT c.id_user FROM accounts a JOIN connections c ON c.id = a.id_connection WHERE a.id = ?", (i,)
        ).fetchone()
    return row[0] if row and row[0] is not None else -1


def _upsert_connection(db: sqlite3.Connection, conn: dict[str, Any], id_user: int | None) -> None:
    connector = conn.get("connector") or {}
    db.execute(
        "INSERT OR REPLACE INTO connections (id, id_user, connector, state, error, last_update, raw)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            conn["id"],
            id_user if id_user is not None else conn.get("id_user"),
            connector.get("name") if isinstance(connector, dict) else None,
            conn.get("state"),
            conn.get("error"),
            conn.get("last_update"),
            json.dumps({k: v for k, v in conn.items() if k != "accounts"}),
        ),
    )


def _upsert_account(db: sqlite3.Connection, acc: dict[str, Any]) -> None:
    flat = {k: v for k, v in acc.items() if k not in ("transactions", "investments", "market_orders")}
    db.execute(
        "INSERT OR REPLACE INTO accounts"
        " (id, id_connection, name, type, balance, currency, iban, disabled, last_update, raw)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            acc["id"],
            acc.get("id_connection"),
            acc.get("name"),
            acc.get("type"),
            acc.get("balance"),
            _currency(acc),
            acc.get("iban"),
            # an account no longer found at the bank carries `deleted` (Powens Transactions guide › Bank accounts):
            # it leaves the totals like a disabled one, but keeps its transactions (Powens keeps it readable by ID)
            1 if acc.get("disabled") or acc.get("deleted") else 0,
            acc.get("last_update"),
            json.dumps(flat),
        ),
    )
    _record_balance(db, acc["id"])
    # owner by the host's rules (#4): a new or renamed account; a value pinned from the iPhone is never touched
    _assign_by_rules(db, [acc["id"]])
    extras.put_pockets(db, acc)
    for tr in acc.get("transactions") or []:
        if tr.get("deleted"):
            # removed from the bank (Powens "Bank transactions" › Transaction: `deleted` DateTime or null)
            _delete_transaction(db, tr["id"])
            continue
        db.execute(
            "INSERT OR REPLACE INTO transactions (id, id_account, date, value, wording, raw) VALUES (?, ?, ?, ?, ?, ?)",
            (
                tr["id"],
                tr.get("id_account", acc["id"]),
                tr.get("date"),
                tr.get("value"),
                tr.get("wording") or tr.get("original_wording"),
                json.dumps(tr),
            ),
        )
        _feed_put(db, tr["id"])
    if acc.get("disabled") or acc.get("deleted"):
        # Powens deletes a disabled account's investments (API reference "Bank accounts"), and an account no
        # longer found at the bank is out of the totals (#35): whatever the payload still lists, none is live
        _account_investments_gone(db, acc["id"])
        return
    # Powens documents this list as "the new investments that were found", not as the whole portfolio:
    # a position it does not hold is kept (the full list comes from the API, `Store.replace_investments`)
    for inv in acc.get("investments") or []:
        if isinstance(inv, dict) and type(inv.get("id")) is int:  # not a JSON true, which SQLite would store as 1
            _upsert_investment(db, inv, inv.get("id_account", acc["id"]))
            if inv.get("deleted"):
                # pockets follow their position (#45), as on the API list path (`replace_investments`)
                db.execute("DELETE FROM pockets WHERE id_investment = ?", (inv["id"],))


def _delete_connection(db: sqlite3.Connection, conn_id: int) -> None:
    accounts = [r[0] for r in db.execute("SELECT id FROM accounts WHERE id_connection = ?", (conn_id,))]
    for acc_id in accounts:
        _delete_transactions(db, acc_id)
        _account_investments_gone(db, acc_id)
        _record_balance(db, acc_id, disabled=True)
        extras.drop_pockets(db, acc_id)
    db.execute("DELETE FROM accounts WHERE id_connection = ?", (conn_id,))
    db.execute("DELETE FROM connections WHERE id = ?", (conn_id,))


def _apply_connection(db: sqlite3.Connection, payload: dict[str, Any], conn: dict[str, Any]) -> None:
    """Store the connection of a `CONNECTION_SYNCED` or `ACCOUNTS_FETCHED` payload and the accounts it lists
    (`connection.accounts`, BankAccount objects), each updated in place: one row per id. A list item that is not an
    object with an integer `id` is skipped."""
    user = payload.get("user") or {}
    _upsert_connection(db, conn, user.get("id"))
    for acc in conn.get("accounts") or []:
        if not isinstance(acc, dict) or not _is_id(acc.get("id")):
            continue
        acc.setdefault("id_connection", conn["id"])
        _upsert_account(db, acc)
    # the connector may have changed name: accounts of the connection absent from this payload follow the rules too
    _assign_by_rules(db, [r[0] for r in db.execute("SELECT id FROM accounts WHERE id_connection = ?", (conn["id"],))])


def _on_connection_synced(db: sqlite3.Connection, payload: dict[str, Any]) -> None:
    conn = payload.get("connection") or {}
    if "id" not in conn:
        return
    db.execute(
        "INSERT INTO sync_state (id_connection, synced_at) VALUES (?, ?)"
        " ON CONFLICT (id_connection) DO UPDATE SET synced_at = excluded.synced_at",
        (conn["id"], _now()),
    )
    _apply_connection(db, payload, conn)


def _on_accounts_fetched(db: sqlite3.Connection, payload: dict[str, Any]) -> None:
    """Powens: "emitted during a sync after bank accounts have been synchronized, but before the transactions are
    processed" (bank-accounts.md, "Accounts fetched", lines 118-124). The connection and its accounts are stored
    like a `CONNECTION_SYNCED`, without its sync mark: the sync is not over. A connection that has had no accepted
    `CONNECTION_SYNCED` and that Powens does not report as failed (`state`) is syncing from now on, until its first
    one or `SYNC_TIMEOUT_SECONDS` (the stored entry takes over from case (a) of #53)."""
    conn = payload.get("connection")
    if not isinstance(conn, dict) or not _is_id(conn.get("id")):
        return
    _apply_connection(db, payload, conn)
    if not isinstance(conn.get("state"), str):
        db.execute(
            "INSERT INTO sync_state (id_connection, requested_at) VALUES (?, ?)"
            " ON CONFLICT (id_connection) DO UPDATE SET requested_at = excluded.requested_at WHERE synced_at IS NULL",
            (conn["id"], _now()),
        )


def _on_account_synced(db: sqlite3.Connection, payload: dict[str, Any]) -> None:
    if "id" in payload:
        _upsert_account(db, payload)


def _on_account_found(db: sqlite3.Connection, payload: dict[str, Any]) -> None:
    """Powens: "emitted after a new bank account was discovered", with `id`, `id_user`, `id_connection`, `disabled`
    (the discovery date: "New accounts are disabled by default") and `type` only (bank-accounts.md, "Account found",
    lines 167-173). An account the store does not hold is added with those fields, so it is listed (disabled, out of
    the totals); one it holds is left as it is: the event has nothing it lacks, and a replay must not disable an
    account that was enabled since. Name and balance come with `ACCOUNT_ENABLED`: Powens does not sync a disabled
    account (bank-accounts.md, `disabled` property line 183, "Life cycle" lines 92-113, and "Accounts fetched" line 122,
    "the activated bank accounts")."""
    if not _is_id(payload.get("id")):
        return
    conn_id = payload.get("id_connection")
    db.execute(
        "INSERT OR IGNORE INTO accounts (id, id_connection, type, disabled, raw) VALUES (?, ?, ?, ?, ?)",
        (
            payload["id"],
            conn_id if _is_id(conn_id) else None,
            payload.get("type") if isinstance(payload.get("type"), str) else None,
            1 if payload.get("disabled") else 0,
            json.dumps(payload),
        ),
    )


def _on_account_enabled(db: sqlite3.Connection, payload: dict[str, Any]) -> None:
    """Powens: "emitted after a bank account was enabled. The `disabled` property in the request will be `null`"
    (bank-accounts.md, "Account enabled", lines 161-165): the counterpart of `ACCOUNT_DISABLED`. The payload is a
    BankAccount object and is applied like an `ACCOUNT_SYNCED` one (`_upsert_account`, the one mapping): a disabled
    account is not synchronized (the `disabled` property, line 183; "Life cycle", lines 92-113), so a stub made by
    `ACCOUNT_FOUND` has no name, balance or currency until this event brings them. Its transactions and positions,
    which Powens deleted when it was disabled, come back with its next sync. An unknown account, a payload that
    still carries a `disabled` date, or an account no longer found at the bank (`deleted`) changes nothing (the id
    is logged, never a field)."""
    acc_id = payload.get("id")
    if not _is_id(acc_id):
        return
    stored = db.execute("SELECT id_connection FROM accounts WHERE id = ?", (acc_id,)).fetchone()
    if stored is None:
        log.info("ACCOUNT_ENABLED for account %s ignored: the store does not hold it (event kept raw)", acc_id)
        return
    if payload.get("disabled") or payload.get("deleted"):
        log.info("ACCOUNT_ENABLED for account %s ignored: the payload says it is still disabled or deleted", acc_id)
        return
    acc = dict(payload)
    if not _is_id(acc.get("id_connection")):
        acc["id_connection"] = stored["id_connection"]  # never unlink the account from its connection
    _upsert_account(db, acc)


def _on_connection_deleted(db: sqlite3.Connection, payload: dict[str, Any]) -> None:
    conn = payload.get("connection", payload)
    if "id" in conn:
        _delete_connection(db, conn["id"])


def _on_account_disabled(db: sqlite3.Connection, payload: dict[str, Any]) -> None:
    # Powens deletes a disabled account's transactions and investments: transactions go, positions are flagged
    if "id" in payload:
        _delete_transactions(db, payload["id"])
        _account_investments_gone(db, payload["id"])
        db.execute("UPDATE accounts SET disabled = 1 WHERE id = ?", (payload["id"],))
        _record_balance(db, payload["id"])
        extras.drop_pockets(db, payload["id"])


_HANDLERS = {
    "CONNECTION_SYNCED": _on_connection_synced,
    "ACCOUNTS_FETCHED": _on_accounts_fetched,
    "ACCOUNT_SYNCED": _on_account_synced,
    "ACCOUNT_FOUND": _on_account_found,
    "ACCOUNT_ENABLED": _on_account_enabled,
    "CONNECTION_DELETED": _on_connection_deleted,
    "ACCOUNT_DISABLED": _on_account_disabled,
}
