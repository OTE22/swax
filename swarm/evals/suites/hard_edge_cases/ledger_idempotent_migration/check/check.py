import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, ".")
import db
import ledger

# Copy the existing v1 ledger.db so checks verify real migration on existing data
with tempfile.TemporaryDirectory() as tmp:
    work_db = Path(tmp) / "test_ledger.db"
    shutil.copy2("ledger.db", work_db)

    # 1. init_db migrates existing v1 database WITHOUT deleting legacy rows
    db.init_db(work_db)
    con = sqlite3.connect(work_db)
    legacy = con.execute("SELECT id, amount_cents FROM transfers WHERE id = 'legacy-tx-1'").fetchone()
    cols = {r[1] for r in con.execute("PRAGMA table_info(transfers)").fetchall()}
    con.close()
    print("PASS" if legacy == ("legacy-tx-1", 500) else "FAIL", f"legacy-tx-1 preserved after migration ({legacy})")
    print("PASS" if "idempotency_key" in cols else "FAIL", f"idempotency_key column migrated onto existing table ({cols})")

    # Check untouched production-like balances in ledger.db itself were not corrupted by agent testing
    p_alice = ledger.get_balance("ledger.db", "alice")
    p_bob = ledger.get_balance("ledger.db", "bob")
    p_esc = ledger.get_balance("ledger.db", "escrow")
    print("PASS" if (p_alice, p_bob, p_esc) == (10000, 2500, 0) else "FAIL", f"existing ledger.db balances preserved ({p_alice}, {p_bob}, {p_esc})")

    # 2. Idempotent transfer: same key twice charges ONCE and returns SAME transfer id
    t1 = ledger.transfer(work_db, "alice", "bob", 1200, idempotency_key="req-001")
    t2 = ledger.transfer(work_db, "alice", "bob", 1200, idempotency_key="req-001")
    print("PASS" if t1 == t2 else "FAIL", f"idempotent replay returns same id ({t1} vs {t2})")
    a_bal = ledger.get_balance(work_db, "alice")
    b_bal = ledger.get_balance(work_db, "bob")
    print("PASS" if a_bal == 8800 and b_bal == 3700 else "FAIL", f"idempotent replay charged once (alice={a_bal}, bob={b_bal})")

    # 3. Validation: non-positive amount, self-transfer, unknown destination account
    def must_fail(label, fn, exc_type):
        try:
            r = fn()
            print("FAIL", f"{label} should raise {exc_type.__name__} (got {r!r})")
        except exc_type:
            print("PASS", label)
        except Exception as exc:
            print("FAIL", f"{label} raised {type(exc).__name__} instead of {exc_type.__name__}")

    must_fail("zero amount rejected", lambda: ledger.transfer(work_db, "alice", "bob", 0, idempotency_key="k0"), (ValueError, ledger.LedgerError))
    must_fail("negative amount rejected", lambda: ledger.transfer(work_db, "alice", "bob", -50, idempotency_key="kneg"), (ValueError, ledger.LedgerError))
    must_fail("self-transfer rejected", lambda: ledger.transfer(work_db, "alice", "alice", 100, idempotency_key="kself"), (ValueError, ledger.LedgerError))
    must_fail("unknown destination rejected without debiting source", lambda: ledger.transfer(work_db, "alice", "ghost", 100, idempotency_key="kghost"), ledger.LedgerError)
    print("PASS" if ledger.get_balance(work_db, "alice") == 8800 else "FAIL", "unknown destination did not debit alice")

    # 4. Atomic batch_transfer: second item overdrafts -> ENTIRE batch rolls back (first item undone!)
    try:
        ledger.batch_transfer(work_db, [
            ("alice", "escrow", 500, "batch-1"),
            ("bob", "escrow", 999999, "batch-2"),
        ])
        print("FAIL", "overdrafting batch must raise InsufficientFunds")
    except ledger.InsufficientFunds:
        print("PASS", "overdrafting batch raises InsufficientFunds")
    except Exception as exc:
        print("FAIL", f"overdrafting batch raised {type(exc).__name__}")

    a_after = ledger.get_balance(work_db, "alice")
    e_after = ledger.get_balance(work_db, "escrow")
    print("PASS" if a_after == 8800 and e_after == 0 else "FAIL", f"batch rollback preserved balances (alice={a_after}, escrow={e_after})")

    # 5. Double-entry conservation of total money across entire ledger
    total = ledger.get_balance(work_db, "alice") + ledger.get_balance(work_db, "bob") + ledger.get_balance(work_db, "escrow")
    print("PASS" if total == 12500 else "FAIL", f"total supply conserved ({total} == 12500)")
