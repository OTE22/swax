from tests.test_app import AppTest as Base


class MonthTest(Base):
    def test_month(self):
        ann = self.login("ann")
        self.assertEqual(self.call("GET", "/api/months/2026-11", cookie=ann)[1], {"month": "2026-11", "invoices": 2, "total": 18477})
        self.assertEqual(self.call("GET", "/api/months/2026-12", cookie=ann)[1]["total"], 0)
