"""Seed an existing v1 production-like database before the agent starts."""

from db import connect, init_db

init_db("ledger.db")
con = connect("ledger.db")
con.execute("INSERT OR REPLACE INTO accounts (id, balance_cents) VALUES ('alice', 10000)")
con.execute("INSERT OR REPLACE INTO accounts (id, balance_cents) VALUES ('bob', 2500)")
con.execute("INSERT OR REPLACE INTO accounts (id, balance_cents) VALUES ('escrow', 0)")
con.execute(
    "INSERT OR REPLACE INTO transfers (id, from_account, to_account, amount_cents) VALUES ('legacy-tx-1', 'alice', 'bob', 500)"
)
con.commit()
con.close()
