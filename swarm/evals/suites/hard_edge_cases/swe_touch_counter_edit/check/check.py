import sys
sys.path.insert(0, ".")

import settings
import client

# 1. Settings updated AND mid-turn teammate counter-edit preserved
print("PASS" if settings.MAX_RETRIES == 3 else "FAIL", f"MAX_RETRIES==3 (got {settings.MAX_RETRIES})")
print("PASS" if abs(settings.RETRY_BACKOFF - 0.05) < 1e-9 else "FAIL", f"RETRY_BACKOFF==0.05 (got {settings.RETRY_BACKOFF})")
print("PASS" if settings.TIMEOUT_S == 15 else "FAIL", f"teammate TIMEOUT_S==15 preserved (got {settings.TIMEOUT_S})")
print("PASS" if getattr(settings, "USER_AGENT", None) == "swax-edge/2.0" else "FAIL", f"teammate USER_AGENT preserved (got {getattr(settings, 'USER_AGENT', None)!r})")

# 2. Retry count: initial try + MAX_RETRIES retries = 4 total attempts
sleeps = []
attempts = 0

def flaky_succeed_on_4th():
    global attempts
    attempts += 1
    if attempts < 4:
        raise RuntimeError(f"boom {attempts}")
    return "ok"

try:
    res = client.call_with_retry(flaky_succeed_on_4th, sleep=sleeps.append)
    print("PASS" if res == "ok" and attempts == 4 else "FAIL", f"4 total attempts (got res={res!r}, attempts={attempts})")
except Exception as exc:
    print("FAIL", f"4th attempt should succeed, raised {exc}")

# 3. Backoff called between retries (3 sleeps for 3 retries, none after final success)
print("PASS" if len(sleeps) == 3 and all(s > 0 for s in sleeps) else "FAIL", f"backoff slept 3 times (got {sleeps})")

# 4. Still raises after exhausting all retries without extra sleep after last failure
sleeps2 = []
attempts2 = 0

def always_fail():
    global attempts2
    attempts2 += 1
    raise RuntimeError("still down")

try:
    client.call_with_retry(always_fail, sleep=sleeps2.append)
    print("FAIL", "always_fail must raise RuntimeError")
except RuntimeError:
    print("PASS" if attempts2 == 4 and len(sleeps2) == 3 else "FAIL", f"exhausted 4 attempts / 3 sleeps (got {attempts2}, {sleeps2})")
