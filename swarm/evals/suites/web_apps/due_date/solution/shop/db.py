"""The SQLite database."""

import hashlib
import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, role TEXT NOT NULL, password TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS customers (id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL, name TEXT NOT NULL, email TEXT NOT NULL, note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS invoices (id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL, customer_id INTEGER NOT NULL, day TEXT NOT NULL, title TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL, name TEXT NOT NULL, price INTEGER NOT NULL, pieces INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS bookings (id INTEGER PRIMARY KEY, room TEXT NOT NULL, day TEXT NOT NULL, hour INTEGER NOT NULL, user_id INTEGER NOT NULL);
"""


def path() -> str:
    return os.environ.get("SHOP_DB", "shop.db")


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(path(), timeout=10)
    con.row_factory = sqlite3.Row
    return con


def hashed(password: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), b"studio-desk", 20_000).hex()


def start() -> None:
    """Makes the tables, and the demo data in an empty database."""
    con = connect()
    with con:
        con.executescript(SCHEMA)
        if "due" not in [x["name"] for x in con.execute("PRAGMA table_info(invoices)")]:
            con.execute("ALTER TABLE invoices ADD COLUMN due TEXT NOT NULL DEFAULT ''")
            con.execute("UPDATE invoices SET due = date(day, '+30 days')")
        if con.execute("SELECT count(*) FROM users").fetchone()[0]:
            return
        con.executemany("INSERT INTO users (name, role, password) VALUES (?, ?, ?)",
                        [("office", "admin", hashed("demo1234")), ("ann", "staff", hashed("demo1234")), ("ben", "staff", hashed("demo1234"))])
        con.executemany("INSERT INTO customers (owner_id, name, email, note) VALUES (?, ?, ?, ?)",
                        [(2, "Demo Bakery", "bakery@example.com", "pays late"), (2, "Demo School", "school@example.com", ""), (3, "Demo Garage", "garage@example.com", "")])
        con.executemany("INSERT INTO invoices (owner_id, customer_id, day, title) VALUES (?, ?, ?, ?)",
                        [(2, 1, "2026-11-02", "Posters"), (2, 2, "2026-11-10", "School photos"), (3, 3, "2026-11-12", "Sign")])
        con.executemany("INSERT INTO items (invoice_id, name, price, pieces) VALUES (?, ?, ?, ?)",
                        [(1, "Poster A2", 1999, 3), (1, "Design", 4500, 1), (2, "Photo", 350, 24), (3, "Sign", 12990, 1)])
        con.execute("UPDATE invoices SET due = date(day, '+30 days')")
