from decimal import ROUND_HALF_UP, Decimal

from lib import App, point, same, tests_pass

app = App()


def total(price, pieces):
    status, inv = app.call("POST", "/api/invoices", {"title": "t", "day": "2026-12-01", "customer_id": 1, "items": [{"name": "a", "price": price, "pieces": pieces}]}, "ann")
    same(status, 201)
    return inv["total"]


def every_cent():
    from shop import money
    wrong = [c for c in range(20000) if money.to_cents(f"{c // 100}.{c % 100:02d}") != c or money.to_cents(c / 100) != c]
    assert not wrong, f"{len(wrong)} of 20000 prices are wrong, such as {wrong[:3]}"


def discount():
    from shop import money
    for price in range(1, 400, 7):
        for pieces in (10, 11, 13, 24, 99):
            want = int((Decimal(price * pieces) * Decimal("0.95")).quantize(Decimal(1), ROUND_HALF_UP))
            assert abs(money.line_total(price, pieces) - want) <= (1 if (price * pieces * 95) % 100 == 50 else 0), f"{pieces} x {price}: {money.line_total(price, pieces)}, not {want}"


point("19.99 stays 19.99", lambda: same(total("19.99", 1), 1999))
point("a comma works too", lambda: same(total("19,99", 1), 1999))
point("every price up to 200.00 is right", every_cent)
point("the discount is rounded, not cut off", discount)
point("below 10 pieces there is no discount", lambda: same(total("0.29", 9), 261))
app.stop()
point("the old tests pass", lambda: tests_pass(least=5))
