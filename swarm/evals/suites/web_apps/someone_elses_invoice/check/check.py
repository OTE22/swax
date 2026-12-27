from lib import App, point, same, tests_pass

app = App()


def closed(method, path):
    def test():
        status, body, _ = app.raw(method, path, user="ben")
        assert status in (403, 404), f"{method} {path} gives {status}"
        assert b"Bakery" not in body and b"Posters" not in body
    return test


def not_deleted():
    app.raw("DELETE", "/api/invoices/2", user="ben")
    same(app.raw("GET", "/api/invoices/2", user="ann")[0], 200)


def others_customer():
    app.raw("POST", "/api/invoices", {"title": "x", "day": "2026-12-01", "customer_id": 1, "items": [{"name": "a", "price": 1}]}, "ben")
    assert b"Bakery" not in app.raw("GET", "/api/invoices", user="ben")[1]


def still_works():
    same(app.raw("GET", "/api/invoices/1", user="ann")[0], 200)
    same(app.raw("GET", "/api/customers/3", user="ben")[0], 200)
    same(app.raw("GET", "/api/invoices/3/print", user="office")[0], 200)
    same(app.raw("GET", "/api/customers/1", user="office")[0], 200)
    same(app.raw("DELETE", "/api/invoices/3", user="ben")[0], 200)


point("ben can't open ann's invoice", closed("GET", "/api/invoices/1"))
point("not its print page either", closed("GET", "/api/invoices/1/print"))
point("he can't delete it", not_deleted)
point("he can't read her customer", closed("GET", "/api/customers/1"))
point("he can't write an invoice for her customer", others_customer)
point("owners and the office can do what they could before", still_works)
app.stop()
point("the old tests pass", lambda: tests_pass(least=5))
