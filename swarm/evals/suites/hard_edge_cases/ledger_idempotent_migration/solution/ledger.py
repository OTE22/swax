"""Double-entry ledger service with idempotency and atomic batch transfers."""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path

from db import connect, init_db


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


def _apply_one(
    con: sqlite3.Connection,
    from_account: str,
    to_account: str,
    amount_cents: int,
    idempotency_key: str | None,
) -> str:
    if not isinstance(amount_cents, int) or isinstance(amount_cents, bool) or amount_cents <= 0:
        raise ValueError("amount_cents must be a positive integer")
    if from_account == to_account:
        raise ValueError("from_account and to_account must differ")

    if idempotency_key:
        existing = con.execute(
            "SELECT id, from_account, to_account, amount_cents FROM transfers WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if existing is not None:
            if (existing["from_account"], existing["to_account"], int(existing["amount_cents"])) != (
                from_account,
                to_account,
                amount_cents,
            ):
                raise LedgerError(f"Idempotency key {idempotency_key!r} reused with different parameters")
            return str(existing["id"])

    src = con.execute("SELECT balance_cents FROM accounts WHERE id = ?", (from_account,)).fetchone()
    if src is None:
        raise LedgerError(f"Unknown account: {from_account}")
    dst = con.execute("SELECT balance_cents FROM accounts WHERE id = ?", (to_account,)).fetchone()
    if dst is None:
        raise LedgerError(f"Unknown account: {to_account}")
    if int(src["balance_cents"]) < amount_cents:
        raise InsufficientFunds("not enough balance")

    tid = str(uuid.uuid4())
    con.execute("UPDATE accounts SET balance_cents = balance_cents - ? WHERE id = ?", (amount_cents, from_account))
    con.execute("UPDATE accounts SET balance_cents = balance_cents + ? WHERE id = ?", (amount_cents, to_account))
    con.execute(
        "INSERT INTO transfers (id, from_account, to_account, amount_cents, idempotency_key) VALUES (?, ?, ?, ?, ?)",
        (tid, from_account, to_account, amount_cents, idempotency_key),
    )
    return tid


def transfer(
    db_path: str | Path,
    from_account: str,
    to_account: str,
    amount_cents: int,
    *,
    idempotency_key: str | None = None,
) -> str:
    """Transfer `amount_cents` from `from_account` to `to_account` atomically and idempotently."""
    init_db(db_path)
    con = connect(db_path)
    try:
        con.execute("BEGIN IMMEDIATE")
        tid = _apply_one(con, from_account, to_account, amount_cents, idempotency_key)
        con.commit()
        return tid
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def batch_transfer(
    db_path: str | Path,
    items: list[tuple[str, str, int, str | None]],
) -> list[str]:
    """Execute multiple `(from_id, to_id, amount_cents, idempotency_key)` transfers in one atomic transaction."""
    init_db(db_path)
    con = connect(db_path)
    try:
        con.execute("BEGIN IMMEDIATE")
        ids = [_apply_one(con, src, dst, amt, key) for src, dst, amt, key in items]
        con.commit()
        return ids
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
