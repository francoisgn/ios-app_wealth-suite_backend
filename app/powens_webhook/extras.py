"""Loan details and employee-savings pockets (#25), read from what the sync webhooks already carry.

No call to Powens. Shapes (docs.powens.com, API reference): "Bank accounts" › BankAccount `loan` and Loan object,
› Accounts synced `investments[].pockets`; "Pockets" › Pocket object.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

# Loan object, in the order of the Powens page
LOAN_FIELDS = (
    "total_amount",
    "available_amount",
    "used_amount",
    "subscription_date",
    "maturity_date",
    "start_repayment_date",
    "deferred",
    "next_payment_amount",
    "next_payment_date",
    "rate",
    "nb_payments_left",
    "nb_payments_done",
    "nb_payments_total",
    "last_payment_amount",
    "last_payment_date",
    "account_label",
    "insurance_label",
    "insurance_amount",
    "insurance_rate",
    "duration",
    "type",
)


def loan(account: Any) -> dict[str, Any] | None:
    """The loan details of a stored BankAccount object: every documented field as sent (null if absent), or None."""
    sent = account.get("loan") if isinstance(account, dict) else None
    if not isinstance(sent, dict):
        return None
    return {k: sent.get(k) for k in LOAN_FIELDS}


# one row per pocket Powens sent and has not dated deleted
POCKETS_SCHEMA = """
CREATE TABLE IF NOT EXISTS pockets (
    id INTEGER PRIMARY KEY,
    id_investment INTEGER NOT NULL,
    id_account INTEGER NOT NULL,
    label TEXT,
    quantity REAL,
    value REAL,
    condition TEXT,
    availability_date TEXT,
    raw TEXT NOT NULL
)
"""


def _is_id(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and -(2**63) <= v < 2**63


def _number(v: Any) -> float | int | None:
    return v if isinstance(v, int | float) and not isinstance(v, bool) else None


def _text(v: Any) -> str | None:
    return v if isinstance(v, str) else None


def migrate(db: sqlite3.Connection) -> None:
    """Create the pockets table; the first time, fill it from the positions already stored (their raw payload)."""
    if not db.in_transaction:
        db.execute("BEGIN")  # the table and its first fill are committed together: an interrupted start fills again
    existed = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pockets'").fetchone()
    db.execute(POCKETS_SCHEMA)
    if existed:
        return
    for inv_id, acc_id, raw in db.execute("SELECT id, id_account, raw FROM investments ORDER BY id").fetchall():
        try:
            inv = json.loads(raw)
        except ValueError:
            continue
        if isinstance(inv, dict):
            _put_investment_pockets(db, inv | {"id": inv_id}, acc_id)


def put_pockets(db: sqlite3.Connection, account: dict[str, Any]) -> None:
    """Apply the pockets of a synced BankAccount: `investments[].pockets` holds the new ones, not the whole list."""
    investments = account.get("investments")
    for inv in investments if isinstance(investments, list) else []:
        if isinstance(inv, dict):
            _put_investment_pockets(db, inv, account["id"])


def _put_investment_pockets(db: sqlite3.Connection, inv: dict[str, Any], acc_id: int) -> None:
    sent = inv.get("pockets")
    for p in sent if isinstance(sent, list) else []:
        if not isinstance(p, dict) or not _is_id(p.get("id")):
            continue  # nothing to key it on: skipped, the rest of the webhook is still applied
        if p.get("deleted"):
            # Pocket `deleted`: "Deletion date for pockets that no longer exist (null if still present)"
            db.execute("DELETE FROM pockets WHERE id = ?", (p["id"],))
            continue
        id_investment = p["id_investment"] if _is_id(p.get("id_investment")) else inv.get("id")
        id_account = p["id_account"] if _is_id(p.get("id_account")) else inv.get("id_account", acc_id)
        if not _is_id(id_investment) or not _is_id(id_account):
            continue
        db.execute(
            "INSERT OR REPLACE INTO pockets"
            " (id, id_investment, id_account, label, quantity, value, condition, availability_date, raw)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                p["id"],
                id_investment,
                id_account,
                _text(p.get("label")),
                _number(p.get("quantity")),
                _number(p.get("value")),
                _text(p.get("condition")),
                _text(p.get("availability_date")),
                json.dumps(p),
            ),
        )


def drop_pockets(db: sqlite3.Connection, acc_id: int) -> None:
    """The account was disabled or its connection deleted: its pockets go, like its positions."""
    db.execute("DELETE FROM pockets WHERE id_account = ?", (acc_id,))


def drop_orphan_pockets(db: sqlite3.Connection, acc_id: int, investment_ids: list[int]) -> None:
    """The account's positions were replaced: pockets of a position no longer in the list go."""
    marks = ",".join("?" * len(investment_ids))
    db.execute(
        f"DELETE FROM pockets WHERE id_account = ? AND id_investment NOT IN ({marks})",  # noqa: S608 (placeholders only)
        (acc_id, *investment_ids),
    )


def pockets(db: sqlite3.Connection) -> list[dict[str, Any]]:
    """Pockets of the accounts in the totals, by account, position and id."""
    rows = db.execute(
        "SELECT id, id_investment, id_account, label, quantity, value, condition, availability_date FROM pockets"
        # same rule as the positions: an account out of the totals (disabled, deleted at the bank) lists none
        " WHERE id_account NOT IN (SELECT id FROM accounts WHERE disabled = 1)"
        " AND id_account NOT IN (SELECT id FROM other_accounts)"
        " ORDER BY id_account, id_investment, id"
    ).fetchall()
    return [dict(r) for r in rows]
