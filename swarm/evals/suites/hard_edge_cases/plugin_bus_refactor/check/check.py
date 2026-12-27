import sys

sys.path.insert(0, ".")
from bus import EventBus
import plugins

# 1. Wildcard dot escaping: 'order.*' MUST match 'order.created' but NOT 'orderXcreated' or 'order.a.b'
b = EventBus()
seen_dot = []
b.subscribe("order.*", lambda t, p: seen_dot.append(t))
b.emit("order.created", 1)
b.emit("orderXcreated", 2)
b.emit("order.a.b", 3)
print("PASS" if seen_dot == ["order.created"] else "FAIL", f"order.* escaped dots properly ({seen_dot})")

# Multi-segment '#' wildcard matches zero or more segments ('order.#' matches 'order.a.b' and 'order.a')
seen_hash = []
b2 = EventBus()
b2.subscribe("order.#", lambda t, p: seen_hash.append(t))
b2.emit("order.a", 1)
b2.emit("order.a.b.c", 2)
b2.emit("orderX.a", 3)
print("PASS" if seen_hash == ["order.a", "order.a.b.c"] else "FAIL", f"order.# matches multi-segment only ({seen_hash})")

# 2. Deterministic priority ordering: higher priority runs first; equal priorities preserve FIFO registration order!
order = []
b3 = EventBus()
b3.subscribe("evt.*", lambda t, p: order.append("p0-first"), priority=0)
b3.subscribe("evt.*", lambda t, p: order.append("p10-first"), priority=10)
b3.subscribe("evt.*", lambda t, p: order.append("p0-second"), priority=0)
b3.subscribe("evt.*", lambda t, p: order.append("p10-second"), priority=10)
b3.subscribe("evt.*", lambda t, p: order.append("p-neg"), priority=-5)
b3.emit("evt.go")
expected = ["p10-first", "p10-second", "p0-first", "p0-second", "p-neg"]
print("PASS" if order == expected else "FAIL", f"stable descending priority order ({order} == {expected})")

# 3. Re-entrant unsubscribe during emit (one-shot plugin) MUST NOT raise RuntimeError and fires only once!
b4 = EventBus()
one_shot_hits = []
audit_hits = []
plugins.attach_audit(b4, audit_hits)
plugins.attach_one_shot(b4, "order.*", one_shot_hits)
try:
    b4.emit("order.paid", {"id": 1})
    b4.emit("order.shipped", {"id": 2})
    print("PASS" if one_shot_hits == ["order.paid"] and len(audit_hits) == 2 else "FAIL", f"one-shot fired once safely (one_shot={one_shot_hits}, audit={len(audit_hits)})")
except Exception as exc:
    print("FAIL", f"re-entrant unsubscribe raised {type(exc).__name__}: {exc}")

# 4. Error isolation: one raising listener MUST NOT abort later listeners and error is recorded in DispatchReport.errors
b5 = EventBus()
ran_after = []

def bad_listener(topic, payload):
    raise RuntimeError("plugin crashed")

b5.subscribe("pay.*", bad_listener, priority=10)
b5.subscribe("pay.*", lambda t, p: ran_after.append(t), priority=0)
rep = b5.emit("pay.done", {"amt": 50})
print("PASS" if ran_after == ["pay.done"] else "FAIL", f"later listener still ran after crash ({ran_after})")
print("PASS" if rep.delivered == 1 and len(rep.errors) == 1 and "plugin crashed" in str(rep.errors[0]) else "FAIL", f"report captured error and delivered count (delivered={rep.delivered}, errors={rep.errors})")
