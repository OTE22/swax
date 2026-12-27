"""SQLite connection & idempotent schema migration."""

from __future__ import annotations

import sqlite3
from pathlib import Path


def connect(db_path: str | Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def init_db(db_path: str | Path) -> None:
    """Create initial tables if missing and migrate existing v1 schemas cleanly."""
    con = connect(db_path)
    try:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id TEXT PRIMARY KEY,
                balance_cents INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS transfers (
                id TEXT PRIMARY KEY,
                from_account TEXT NOT NULL,
                to_account TEXT NOT NULL,
                amount_cents INTEGER NOT NULL,
                idempotency_key TEXT
            );
            """
        )
        cols = {row[1] for row in con.execute("PRAGMA table_info(transfers)").fetchall()}
        if "idempotency_key" not in cols:
            con.execute("ALTER TABLE transfers ADD COLUMN idempotency_key TEXT")
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_transfers_idempotency_key "
            "ON transfers (idempotency_key) WHERE idempotency_key IS NOT NULL"
        )
        con.commit()
    finally:
        con.close()
