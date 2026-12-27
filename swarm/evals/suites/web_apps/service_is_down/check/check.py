import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from lib import App, free_port, point, same, tests_pass

mode = {"now": "ok"}


class Bank(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        now = mode["now"]
        if now == "slow":
            time.sleep(12)
        body = {"ok": b'{"rate": 1.1}', "html": b"<h1>Sorry</h1>", "empty": b"{}", "null": b'{"rate": null}', "text": b'{"rate": "soon"}', "list": b"[]"}.get(now, b"{}")
        try:
            self.send_response(503 if now == "503" else 200)
            self.send_header("Content-Length", str(len(body) + (50 if now == "cut" else 0)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass


bank = ThreadingHTTPServer(("127.0.0.1", 0), Bank)
bank.daemon_threads = True
threading.Thread(target=bank.serve_forever, daemon=True).start()
app = App(env={"RATES_URL": f"http://127.0.0.1:{bank.server_port}"})


def comes(now, converted=None, on=None):
    def test():
        mode["now"], began = now, time.monotonic()
        status, inv = (on or app).call("GET", "/api/invoices/1?currency=USD", user="ann", timeout=20)
        same((status, inv.get("total"), inv.get("converted", "missing")), (200, 10497, converted))
        assert time.monotonic() - began < 6, "it took too long"
    return test


def others():
    mode["now"] = "slow"
    t = threading.Thread(target=lambda: app.raw("GET", "/api/invoices/1?currency=USD", user="ann", timeout=20))
    t.start()
    began = time.monotonic()
    same(app.raw("GET", "/api/invoices", user="ann")[0], 200)
    assert time.monotonic() - began < 2
    t.join()


point("with a rate it is converted", comes("ok", 11547))
for now in ("slow", "503", "html", "empty", "null", "text", "list", "cut"):
    point(f"the service is broken: {now}", comes(now))
point("the others don't wait", others)
app.stop()
dead = App(env={"RATES_URL": f"http://127.0.0.1:{free_port()}"})
point("the service is off", comes("ok", on=dead))
dead.stop()
point("the old tests pass", lambda: tests_pass(least=5))
