from tests.test_app import AppTest as Base


class ExportTest(Base):
    def test_export(self):
        status, text = self.call("GET", "/api/export/2026-11", cookie=self.login("ann"))
        self.assertEqual(status, 200)
        self.assertIn("1;2026-11-02;Demo Bakery;Posters;104,97", text)
