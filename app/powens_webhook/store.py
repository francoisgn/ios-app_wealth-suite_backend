"""SQLite store: raw webhook events (idempotent on id_webhook_data) and the current state derived from them."""

from __future__ import annotations

import json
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
"""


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
            db.executescript(SCHEMA)
            # accounts stored by a version without history: their current state is the first observation
            for (acc_id,) in db.execute(
                "SELECT id FROM accounts WHERE id NOT IN (SELECT id_account FROM balance_history) ORDER BY id"
            ).fetchall():
                _record_balance(db, acc_id)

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
        sql = "SELECT id, id_account, date, value, wording FROM transactions WHERE 1 = 1"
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
        with self._conn() as db:
            rows = db.execute(
                "SELECT id, id_account, label, code, quantity, unitvalue, valuation, diff FROM investments"
                " ORDER BY valuation DESC"
            ).fetchall()
        return [dict(r) for r in rows]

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
    if acc.get("investments") is not None:
        # the list is the account's full portfolio: replace it
        db.execute("DELETE FROM investments WHERE id_account = ?", (acc["id"],))
        for inv in acc["investments"]:
            db.execute(
                "INSERT OR REPLACE INTO investments"
                " (id, id_account, label, code, quantity, unitvalue, valuation, diff, raw)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    inv["id"],
                    inv.get("id_account", acc["id"]),
                    inv.get("label"),
                    inv.get("code"),
                    inv.get("quantity"),
                    inv.get("unitvalue"),
                    inv.get("valuation"),
                    inv.get("diff"),
                    json.dumps(inv),
                ),
            )


def _delete_connection(db: sqlite3.Connection, conn_id: int) -> None:
    accounts = [r[0] for r in db.execute("SELECT id FROM accounts WHERE id_connection = ?", (conn_id,))]
    for acc_id in accounts:
        db.execute("DELETE FROM transactions WHERE id_account = ?", (acc_id,))
        db.execute("DELETE FROM investments WHERE id_account = ?", (acc_id,))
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
    # Powens deletes a disabled account's transactions and investments: mirror it
    if "id" in payload:
        db.execute("DELETE FROM transactions WHERE id_account = ?", (payload["id"],))
        db.execute("DELETE FROM investments WHERE id_account = ?", (payload["id"],))
        db.execute("UPDATE accounts SET disabled = 1 WHERE id = ?", (payload["id"],))
        _record_balance(db, payload["id"])


_HANDLERS = {
    "CONNECTION_SYNCED": _on_connection_synced,
    "ACCOUNT_SYNCED": _on_account_synced,
    "CONNECTION_DELETED": _on_connection_deleted,
    "ACCOUNT_DISABLED": _on_account_disabled,
}
