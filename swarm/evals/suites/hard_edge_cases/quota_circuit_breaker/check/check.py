import sys

sys.path.insert(0, ".")
import breaker
import gateway
import limiter


class FakeClock:
    def __init__(self, t: float = 0.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


# 1. Sliding window rejects boundary burst! (3 hits at t=9.8, then 1 hit at t=10.1 with window=10s -> MUST deny!)
clk = FakeClock(9.8)
rl = limiter.RateLimiter(limit=3, window_seconds=10.0, clock=clk)
ok_burst = [rl.allow("t1") for _ in range(3)]
clk.advance(0.3)  # t = 10.1 (only 0.3s later, across fixed-window boundary!)
denied_edge = rl.allow("t1")
clk.advance(9.8)  # t = 19.9 (>10s after 9.8 -> window slid past all 3!)
allowed_after = rl.allow("t1")
print("PASS" if ok_burst == [True, True, True] else "FAIL", f"initial 3 allowed ({ok_burst})")
print("PASS" if denied_edge is False else "FAIL", f"boundary burst denied at t=10.1 ({denied_edge})")
print("PASS" if allowed_after is True else "FAIL", f"allowed after true window expiry at t=19.9 ({allowed_after})")

# Tenant isolation
print("PASS" if rl.allow("t2") is True else "FAIL", "other tenant t2 unaffected")

# 2. Circuit breaker state machine: CLOSED -> OPEN -> HALF_OPEN (single probe!) -> CLOSED with reset failure count
bclk = FakeClock(0.0)
cb = breaker.CircuitBreaker(failure_threshold=2, recovery_timeout=5.0, clock=bclk)
cb.record_failure()
cb.record_failure()
print("PASS" if cb.state == "OPEN" and cb.allow_request() is False else "FAIL", f"opens after threshold ({cb.state})")

bclk.advance(4.9)
print("PASS" if cb.allow_request() is False else "FAIL", "stays OPEN before recovery_timeout")

bclk.advance(0.2)  # t = 5.1 -> HALF_OPEN allows EXACTLY ONE probe at a time!
probe1 = cb.allow_request()
probe2 = cb.allow_request()
print("PASS" if probe1 is True and cb.state == "HALF_OPEN" else "FAIL", f"enters HALF_OPEN after recovery_timeout (probe1={probe1}, state={cb.state})")
print("PASS" if probe2 is False else "FAIL", f"blocks second concurrent probe in HALF_OPEN (probe2={probe2})")

# Probe fails -> immediately re-opens and resets recovery timer!
cb.record_failure()
print("PASS" if cb.state == "OPEN" else "FAIL", f"failed probe re-opens circuit ({cb.state})")
bclk.advance(5.1)
assert cb.allow_request() is True
cb.record_success()
print("PASS" if cb.state == "CLOSED" and cb.failures == 0 else "FAIL", f"successful probe closes circuit and resets failures (state={cb.state}, failures={cb.failures})")

# After recovery, a single failure must NOT immediately re-open (failures were reset to 0!)
cb.record_failure()
print("PASS" if cb.state == "CLOSED" else "FAIL", f"single failure after recovery stays CLOSED ({cb.state})")

# 3. Gateway preserves teammate's mid-turn counter-edit constants AND handles health/rate/breaker cleanly
print("PASS" if getattr(gateway, "HEALTH_PATH", None) == "/healthz" else "FAIL", f"teammate HEALTH_PATH=='/healthz' preserved (got {getattr(gateway, 'HEALTH_PATH', None)!r})")
print("PASS" if getattr(gateway, "STRICT_TENANT_HEADER", None) is True else "FAIL", f"teammate STRICT_TENANT_HEADER==True preserved")

gclk = FakeClock(0.0)
gw = gateway.Gateway(limiter.RateLimiter(2, 10.0, clock=gclk), breaker.CircuitBreaker(2, 5.0, clock=gclk))
# Empty tenant rejected when STRICT_TENANT_HEADER is True
try:
    gw.handle("", lambda: "ok")
    print("FAIL", "empty tenant should raise ValueError")
except ValueError:
    print("PASS", "empty tenant rejected with ValueError")
except Exception as exc:
    print("FAIL", f"empty tenant raised {type(exc).__name__}")

print("PASS" if gw.handle("acme", lambda: "pong") == "pong" else "FAIL", "gateway happy path returns value")
