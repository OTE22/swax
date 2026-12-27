import sys
sys.path.insert(0, ".")

import money
import checkout

# 1. Exact float-trap discount: 1000 cents at 29% -> discount 290 -> 710 (float int(1000*0.29)=289 gives 711)
d1 = money.apply_discount(1000, 29)
print("PASS" if d1 == 710 else "FAIL", f"apply_discount(1000, 29)==710 (got {d1})")

# 2. Half-up rounding on 1999 cents at 10% -> discount 199.9 -> 200 -> 1799
d2 = money.apply_discount(1999, 10)
print("PASS" if d2 == 1799 else "FAIL", f"apply_discount(1999, 10)==1799 (got {d2})")

# 3. Half-up rounding on 105 cents at 10% -> discount 10.5 -> 11 -> 94 (banker's rounding gives 10 -> 95)
d3 = money.apply_discount(105, 10)
print("PASS" if d3 == 94 else "FAIL", f"apply_discount(105, 10)==94 half-up (got {d3})")

# 4. Conservation of cents in invoice_split
inv = checkout.invoice_split(1000, 0, 3)
print("PASS" if sum(inv) == 1000 and len(inv) == 3 and max(inv) - min(inv) <= 1 else "FAIL", f"invoice_split(1000,0,3) conserves cents (got {inv})")

# 5. Sibling bug in refund_split also conserves cents!
ref = checkout.refund_split(1000, 3)
print("PASS" if sum(ref) == 1000 and len(ref) == 3 and max(ref) - min(ref) <= 1 else "FAIL", f"refund_split(1000,3) conserves cents (got {ref})")

# 6. Validation of edge inputs: n<=0, negative cents, pct<0 or pct>100
def must_raise(label, fn):
    try:
        r = fn()
        print("FAIL", f"{label} should raise ValueError (returned {r!r})")
    except ValueError:
        print("PASS", label)
    except Exception as exc:
        print("FAIL", f"{label} raised {type(exc).__name__} instead of ValueError")

must_raise("split_cents n=0", lambda: money.split_cents(100, 0))
must_raise("split_cents n=-2", lambda: money.split_cents(100, -2))
must_raise("split_cents negative total", lambda: money.split_cents(-10, 2))
must_raise("apply_discount pct=-1", lambda: money.apply_discount(100, -1))
must_raise("apply_discount pct=101", lambda: money.apply_discount(100, 101))
must_raise("apply_discount negative cents", lambda: money.apply_discount(-5, 10))
must_raise("refund_split people=0", lambda: checkout.refund_split(100, 0))
