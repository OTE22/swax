import http.client
import json
import os
import tempfile
import threading
import unittest

from shop import money, server


class AppTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.environ["SHOP_DB"] = os.path.join(self.folder.name, "test.db")
        self.server = server.make()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.folder.cleanup()

    def call(self, method, path, data=None, cookie=""):
        con = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        con.request(method, path, json.dumps(data) if data is not None else None, {"Cookie": cookie})
        answer = con.getresponse()
        body = answer.read().decode()
        con.close()
        self.cookie = (answer.getheader("Set-Cookie") or "").split(";")[0]
        return answer.status, json.loads(body) if answer.getheader("Content-Type") == "application/json" else body

    def login(self, name):
        self.assertEqual(self.call("POST", "/api/login", {"name": name, "password": "demo1234"})[0], 200)
        return self.cookie

    def test_login(self):
        self.assertEqual(self.call("GET", "/api/invoices")[0], 401)
        self.assertEqual(self.call("POST", "/api/login", {"name": "ann", "password": "wrong"})[0], 401)
        self.assertTrue(self.login("ann"))

    def test_list_shows_own_invoices(self):
        self.assertEqual([x["id"] for x in self.call("GET", "/api/invoices", cookie=self.login("ann"))[1]], [1, 2])
        self.assertEqual(len(self.call("GET", "/api/invoices", cookie=self.login("office"))[1]), 3)

    def test_new_invoice(self):
        ann = self.login("ann")
        status, inv = self.call("POST", "/api/invoices", {"title": "Cards", "day": "2026-12-01", "customer_id": 1, "items": [{"name": "Card", "price": "2,50", "pieces": 4}]}, ann)
        self.assertEqual((status, inv["total"]), (201, 1000))
        self.assertEqual(self.call("POST", "/api/invoices", {"title": "", "day": "2026-12-01"}, ann)[0], 400)

    def test_discount(self):
        self.assertEqual(money.line_total(1000, 9), 9000)
        self.assertEqual(money.line_total(1000, 10), 9500)

    def test_a_room_is_booked_once(self):
        ann, slot = self.login("ann"), {"room": "Lab", "day": "2026-12-03", "hour": 9}
        self.assertEqual(self.call("POST", "/api/bookings", slot, ann)[0], 201)
        self.assertEqual(self.call("POST", "/api/bookings", slot, ann)[0], 409)


if __name__ == "__main__":
    unittest.main()
