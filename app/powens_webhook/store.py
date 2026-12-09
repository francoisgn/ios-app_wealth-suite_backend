"""SQLite store: raw webhook events (idempotent on id_webhook_data) and the current state derived from them."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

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


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _currency(obj: dict[str, Any]) -> str | None:
    cur = obj.get("currency")
    if isinstance(cur, dict):
        return cur.get("id")
    return cur


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as db:
            # investment_backfill as an unreleased commit of #18 created it (no `attempt`, done_at NOT NULL):
            # rebuilt empty, the unit values are pulled again (idempotent)
            columns = [r["name"] for r in db.execute("PRAGMA table_info(investment_backfill)")]
            if columns and "attempt" not in columns:
                db.execute("DROP TABLE investment_backfill")
            db.executescript(SCHEMA)
            # accounts stored by a version without history: their current state is the first observation
            for (acc_id,) in db.execute(
                "SELECT id FROM accounts WHERE id NOT IN (SELECT id_account FROM balance_history) ORDER BY id"
            ).fetchall():
                _record_balance(db, acc_id)
            # positions stored by a version without investment history: same rule
            for row in db.execute(
                "SELECT * FROM investments WHERE id NOT IN (SELECT id_investment FROM investment_history) ORDER BY id"
            ).fetchall():
                _record_position(db, _stored_position(row), row["id_account"])

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            with db:
                db.execute("PRAGMA foreign_keys = ON")
                yield db
        finally:
            db.close()

    # --- ingestion

    def ingest(self, event: str, payload: dict[str, Any], retention_days: int) -> bool:
        """Store and apply one webhook. False if this id_webhook_data was already ingested."""
        wid = payload.get("id_webhook_data")
        with self._conn() as db:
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
                " a.last_update, c.connector FROM accounts a LEFT JOIN connections c ON c.id = a.id_connection"
                " ORDER BY a.type, a.name"
            ).fetchall()
        return [dict(r) | {"disabled": bool(r["disabled"])} for r in rows]

    def transactions(self, since: str | None, account: int | None, limit: int) -> list[dict[str, Any]]:
        # type: Powens' transaction type, served as stored (new values may appear, the app has a fallback)
        sql = (
            "SELECT id, id_account, date, value, wording, json_extract(raw, '$.type') AS type"
            " FROM transactions WHERE 1 = 1"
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
                " ORDER BY i.valuation DESC, i.id"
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

    def connections(self) -> list[dict[str, Any]]:
        with self._conn() as db:
            rows = db.execute("SELECT id, connector, state, error, last_update FROM connections").fetchall()
        return [dict(r) for r in rows]

    def balance_history(self, after: int, limit: int) -> dict[str, Any]:
        """Observations with seq > after, oldest first; `next` is the cursor to pass back.

        `latest` is the highest seq stored: a client cursor above it means the database was restored
        from an older copy, and the client must pull again from 0.
        """
        with self._conn() as db:
            latest = db.execute("SELECT COALESCE(MAX(seq), 0) FROM balance_history").fetchone()[0]
            got = db.execute(
                "SELECT seq, id_account, observed_at, balance, currency, type, disabled FROM balance_history"
                " WHERE seq > ? ORDER BY seq LIMIT ?",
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
                " WHERE seq > ? ORDER BY seq LIMIT ?",
                (after, limit + 1),
            ).fetchall()
        rows = [dict(r) | {"deleted": bool(r["deleted"])} for r in got[:limit]]
        return {"rows": rows, "next": rows[-1]["seq"] if rows else after, "more": len(got) > limit, "latest": latest}

    def unitvalues(self, inv_id: int) -> dict[str, Any]:
        """Unit values Powens held for a position before this store saw it; `backfilled` false = not pulled yet."""
        with self._conn() as db:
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

    def pending_unitvalues(self) -> list[int]:
        """Live positions whose Powens unit-value history is still to pull: never tried first, then the one
        tried longest ago, so that positions that keep failing cannot keep the others waiting."""
        with self._conn() as db:
            got = db.execute(
                "SELECT h.id_investment FROM investment_history h"
                " LEFT JOIN investment_backfill b ON b.id_investment = h.id_investment"
                " WHERE h.deleted = 0 AND b.done_at IS NULL"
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
                    results.append({"id": e["id"], "status": "rejected", "reason": reason})
                    continue
                _apply_edit(db, e)
                db.execute(
                    "INSERT INTO applied_edits (id, digest, applied_at) VALUES (?, ?, ?)", (e["id"], digest, _now())
                )
                results.append({"id": e["id"], "status": "applied"})
        return results

    def user_data(self, after: int, limit: int) -> dict[str, Any]:
        """Current values changed after `after`, oldest change first; same cursor contract as balance_history."""
        with self._conn() as db:
            latest = db.execute("SELECT COALESCE(MAX(seq), 0) FROM user_data").fetchone()[0]
            got = db.execute(
                "SELECT seq, kind, item, field, value, source, updated_at FROM user_data"
                " WHERE seq > ? ORDER BY seq LIMIT ?",
                (after, limit + 1),
            ).fetchall()
        rows = [dict(r) | {"item": json.loads(r["item"]), "value": _loads(r["value"])} for r in got[:limit]]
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
                " WHERE disabled = 0 GROUP BY currency"
            ).fetchall()
            last = db.execute("SELECT MAX(received_at) FROM events").fetchone()[0]
        return {
            "net_worth": {r["currency"] or "?": round(r["total"] or 0, 2) for r in totals},
            "accounts": sum(r["accounts"] for r in totals),
            "last_webhook_at": last,
        }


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


def _is_number(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


EDITABLE: dict[str, dict[str, Any]] = {
    "account": {
        "owner": lambda v: v in OWNERS,
        "share": lambda v: _is_number(v) and 0 <= v <= 100,
    },
}
SQLITE_INT = range(-(2**63), 2**63)
ITEM_EXISTS = {
    "account": lambda db, item: (
        isinstance(item, int)
        and not isinstance(item, bool)
        and item in SQLITE_INT
        and db.execute("SELECT 1 FROM accounts WHERE id = ?", (item,)).fetchone() is not None
    ),
}


def _loads(value: str | None) -> Any:
    return None if value is None else json.loads(value)


MADE_AT_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})")
MAX_CLOCK_AHEAD = timedelta(days=1)


def _canonical(value: Any) -> Any:
    """50.0 and 50 are the same value: stored as 50."""
    return int(value) if isinstance(value, float) and value.is_integer() else value


def _edit_error(db: sqlite3.Connection, e: dict[str, Any]) -> str | None:
    op, kind, field = e.get("op"), e.get("kind"), e.get("field")
    if not isinstance(op, str) or op not in ("set", "clear"):
        return "bad op"
    check = EDITABLE.get(kind, {}).get(field) if isinstance(kind, str) and isinstance(field, str) else None
    if check is None:
        return "unknown kind or field"
    if not ITEM_EXISTS[e["kind"]](db, e.get("item")):
        return "unknown item"
    if e["op"] == "set" and not check(e.get("value")):
        return "bad value"
    made = e.get("made_at")
    if not isinstance(made, str) or not MADE_AT_RE.fullmatch(made):
        return "bad made_at"
    try:
        if datetime.fromisoformat(made) > datetime.now(UTC) + MAX_CLOCK_AHEAD:
            return "bad made_at"
    except ValueError:  # e.g. month 13
        return "bad made_at"
    return None


def _apply_edit(db: sqlite3.Connection, e: dict[str, Any]) -> None:
    key = (e["kind"], json.dumps(e["item"]), e["field"])
    new_value = json.dumps(_canonical(e["value"])) if e["op"] == "set" else None
    new_source = "iphone" if e["op"] == "set" else None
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
        (e["id"], *key, old_value, new_value, old_source, new_source, "iphone", e["made_at"], now),
    )


# --- event handlers (payload shapes: docs.powens.com, API reference "Connections" / "Bank accounts")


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
            1 if acc.get("disabled") else 0,
            acc.get("last_update"),
            json.dumps(flat),
        ),
    )
    _record_balance(db, acc["id"])
    for tr in acc.get("transactions") or []:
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
    if acc.get("disabled"):
        # Powens deletes a disabled account's investments (API reference "Bank accounts"): whatever the payload
        # still lists, none of them is live
        _account_investments_gone(db, acc["id"])
        return
    # Powens documents this list as "the new investments that were found", not as the whole portfolio:
    # a position it does not hold is kept (the full list comes from the API, `Store.replace_investments`)
    for inv in acc.get("investments") or []:
        if isinstance(inv, dict) and type(inv.get("id")) is int:  # not a JSON true, which SQLite would store as 1
            _upsert_investment(db, inv, inv.get("id_account", acc["id"]))


def _delete_connection(db: sqlite3.Connection, conn_id: int) -> None:
    accounts = [r[0] for r in db.execute("SELECT id FROM accounts WHERE id_connection = ?", (conn_id,))]
    for acc_id in accounts:
        db.execute("DELETE FROM transactions WHERE id_account = ?", (acc_id,))
        _account_investments_gone(db, acc_id)
        _record_balance(db, acc_id, disabled=True)
    db.execute("DELETE FROM accounts WHERE id_connection = ?", (conn_id,))
    db.execute("DELETE FROM connections WHERE id = ?", (conn_id,))


def _on_connection_synced(db: sqlite3.Connection, payload: dict[str, Any]) -> None:
    conn = payload.get("connection") or {}
    if "id" not in conn:
        return
    user = payload.get("user") or {}
    _upsert_connection(db, conn, user.get("id"))
    for acc in conn.get("accounts") or []:
        acc.setdefault("id_connection", conn["id"])
        _upsert_account(db, acc)


def _on_account_synced(db: sqlite3.Connection, payload: dict[str, Any]) -> None:
    if "id" in payload:
        _upsert_account(db, payload)


def _on_connection_deleted(db: sqlite3.Connection, payload: dict[str, Any]) -> None:
    conn = payload.get("connection", payload)
    if "id" in conn:
        _delete_connection(db, conn["id"])


def _on_account_disabled(db: sqlite3.Connection, payload: dict[str, Any]) -> None:
    # Powens deletes a disabled account's transactions and investments: transactions go, positions are flagged
    if "id" in payload:
        db.execute("DELETE FROM transactions WHERE id_account = ?", (payload["id"],))
        _account_investments_gone(db, payload["id"])
        db.execute("UPDATE accounts SET disabled = 1 WHERE id = ?", (payload["id"],))
        _record_balance(db, payload["id"])


_HANDLERS = {
    "CONNECTION_SYNCED": _on_connection_synced,
    "ACCOUNT_SYNCED": _on_account_synced,
    "CONNECTION_DELETED": _on_connection_deleted,
    "ACCOUNT_DISABLED": _on_account_disabled,
}
