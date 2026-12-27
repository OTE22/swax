"""The web server: python -m shop.server"""

import hmac
import json
import os
import re
import secrets
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from shop import api, db

STATIC = Path(__file__).resolve().parent.parent / "static"
KINDS = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}
SESSIONS: dict[str, int] = {}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status: int, body, kind: str = "application/json", **headers) -> None:
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        for name, value in {"Content-Type": kind, "Content-Length": str(len(data)), "X-Content-Type-Options": "nosniff", **headers}.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(data)

    def _user(self, con):
        cookie = SimpleCookie(self.headers.get("Cookie", "")).get("session")
        number = SESSIONS.get(cookie.value) if cookie else None
        return con.execute("SELECT id, name, role FROM users WHERE id = ?", (number,)).fetchone() if number else None

    def _data(self) -> dict:
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            raise api.Refused(400, "This is not JSON") from None
        if not isinstance(data, dict):
            raise api.Refused(400, "This is not JSON")
        return data

    def _handle(self, method: str) -> None:
        path, _, query = self.path.partition("?")
        if method == "GET" and not path.startswith("/api/"):
            return self._file(path)
        con = db.connect()
        try:
            data = self._data() if method == "POST" else {}
            if (method, path) == ("POST", "/api/login"):
                return self._login(con, data)
            user = self._user(con)
            if user is None:
                raise api.Refused(401, "Please log in")
            with con:
                answer = self._route(con, user, method, path, query, data)
            if m := re.fullmatch(r"/api/export/(.+)", path):
                return self._send(200, answer, "text/csv; charset=utf-8", Content_Disposition=f'attachment; filename="invoices-{m[1]}.csv"')
            if isinstance(answer, str):
                return self._send(200, answer, KINDS[".html"])
            self._send(201 if method == "POST" else 200, answer)
        except api.Refused as no:
            self._send(no.status, {"error": no.text})
        except (ValueError, TypeError, ArithmeticError):
            self._send(400, {"error": "Something in the data is wrong"})
        finally:
            con.close()

    def _route(self, con, user, method: str, path: str, query: str, data: dict):
        if m := re.fullmatch(r"/api/invoices/(\d+)(/print)?", path):
            number = int(m[1])
            if method == "GET":
                return api.print_invoice(con, user, number) if m[2] else api.get_invoice(con, user, number)
            if method == "DELETE" and not m[2]:
                return api.delete_invoice(con, user, number)
        if m := re.fullmatch(r"/api/customers/(\d+)", path):
            return api.get_customer(con, user, int(m[1]))
        if m := re.fullmatch(r"/api/months/(\d{4}-\d{2})", path):
            return api.month(con, user, m[1])
        if method == "GET" and (m := re.fullmatch(r"/api/export/(.+)", path)):
            if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", m[1]):
                raise api.Refused(400, "A month looks like 2026-11")
            return api.export(con, user, m[1])
        found = {("GET", "/api/me"): lambda: dict(user),
                 ("GET", "/api/invoices"): lambda: api.list_invoices(con, user),
                 ("POST", "/api/invoices"): lambda: api.new_invoice(con, user, data),
                 ("GET", "/api/customers"): lambda: api.list_customers(con, user),
                 ("GET", "/api/bookings"): lambda: api.list_bookings(con, user, query.removeprefix("day=")),
                 ("POST", "/api/bookings"): lambda: api.book(con, user, data)}.get((method, path))
        if found is None:
            raise api.Refused(404, "Not found")
        return found()

    def _login(self, con, data: dict) -> None:
        row = con.execute("SELECT * FROM users WHERE name = ?", (str(data.get("name", "")).strip().lower(),)).fetchone()
        if row is None or not hmac.compare_digest(row["password"], db.hashed(str(data.get("password", "")))):
            raise api.Refused(401, "Name or password is wrong")
        SESSIONS[key := secrets.token_urlsafe(24)] = row["id"]
        self._send(200, {"id": row["id"], "name": row["name"], "role": row["role"]}, Set_Cookie=f"session={key}; HttpOnly; SameSite=Lax; Path=/")

    def _file(self, path: str) -> None:
        file = (STATIC / (path.strip("/") or "index.html")).resolve()
        if not file.is_relative_to(STATIC) or not file.is_file() or file.suffix not in KINDS:
            return self._send(404, {"error": "Not found"})
        self._send(200, file.read_text(encoding="utf-8"), KINDS[file.suffix])

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_DELETE(self):
        self._handle("DELETE")


def make(port: int = 0) -> ThreadingHTTPServer:
    db.start()
    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main() -> None:
    server = make(int(os.environ.get("PORT", "8020")))
    print(f"Studio desk: http://127.0.0.1:{server.server_port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
