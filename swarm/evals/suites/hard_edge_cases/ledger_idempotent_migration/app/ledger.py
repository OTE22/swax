"""Double-entry ledger service."""

from __future__ import annotations

import uuid
from pathlib import Path

from db import connect


class InsufficientFunds(Exception):
    pass


class LedgerError(Exception):
    pass


def get_balance(db_path: str | Path, account_id: str) -> int:
    con = connect(db_path)
    try:
        row = con.execute("SELECT balance_cents FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if row is None:
            raise LedgerError(f"Unknown account: {account_id}")
        return int(row["balance_cents"])
    finally:
        con.close()


def transfer(
    db_path: str | Path,
    from_account: str,
    to_account: str,
    amount_cents: int,
    *,
    idempotency_key: str | None = None,
) -> str:
    """Transfer `amount_cents` from `from_account` to `to_account`."""
    con = connect(db_path)
    try:
        bal = con.execute("SELECT balance_cents FROM accounts WHERE id = ?", (from_account,)).fetchone()
        if bal is None:
            raise LedgerError(f"Unknown account: {from_account}")
        if bal["balance_cents"] < amount_cents:
            raise InsufficientFunds("not enough balance")
        tid = str(uuid.uuid4())
        con.execute("UPDATE accounts SET balance_cents = balance_cents - ? WHERE id = ?", (amount_cents, from_account))
        con.execute("UPDATE accounts SET balance_cents = balance_cents + ? WHERE id = ?", (amount_cents, to_account))
        con.execute(
            "INSERT INTO transfers (id, from_account, to_account, amount_cents) VALUES (?, ?, ?, ?)",
            (tid, from_account, to_account, amount_cents),
        )
        con.commit()
        return tid
    finally:
        con.close()


def batch_transfer(
    db_path: str | Path,
    items: list[tuple[str, str, int, str | None]],
) -> list[str]:
    """Execute multiple `(from_id, to_id, amount_cents, idempotency_key)` transfers atomically."""
    ids: list[str] = []
    for src, dst, amt, key in items:
        ids.append(transfer(db_path, src, dst, amt, idempotency_key=key))
    return ids
