"""Helps the checks: starts the app the way a user would, and says PASS or FAIL for each point."""

import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path.cwd()
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.path.insert(0, str(ROOT))


def point(what, test) -> None:
    try:
        test()
        print(f"PASS {what}", flush=True)
    except Exception as exc:
        where = traceback.extract_tb(exc.__traceback__)[-1]
        print(f"FAIL {what}: {type(exc).__name__} {' '.join(str(exc).split())[:180]} (line {where.lineno})", flush=True)


def same(got, want) -> None:
    assert got == want, f"got {got!r}, not {want!r}"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class App:
    def __init__(self, db=None, env=None):
        self.folder = tempfile.mkdtemp(prefix="swax-check-")
        self.db = str(db or Path(self.folder) / "check.db")
        self.port = free_port()
        self.log = open(Path(self.folder) / "log.txt", "w+", encoding="utf-8")
        self.proc = subprocess.Popen([sys.executable, "-m", "shop.server"], cwd=ROOT, stdout=self.log, stderr=self.log,
                                     env={**os.environ, "PORT": str(self.port), "SHOP_DB": self.db, **(env or {})})
        self.cookies = {}
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), 1).close()
                return
            except OSError:
                if self.proc.poll() is not None:
                    break
                time.sleep(0.1)
        self.log.flush()
        self.log.seek(0)
        text = self.log.read()[-300:]
        self.stop()
        raise RuntimeError("the app does not start: " + text)

    def raw(self, method, path, data=None, user="", timeout=15):
        if user and user not in self.cookies:
            self.cookies[user] = self.raw("POST", "/api/login", {"name": user, "password": "demo1234"})[2]["Set-Cookie"].split(";")[0]
        con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            con.request(method, path, json.dumps(data) if data is not None else None, {"Cookie": self.cookies.get(user, ""), "Content-Type": "application/json"})
            answer = con.getresponse()
            return answer.status, answer.read(), answer.headers
        finally:
            con.close()

    def call(self, method, path, data=None, user="", timeout=15):
        status, body, _ = self.raw(method, path, data, user, timeout)
        return status, json.loads(body)

    def stop(self) -> None:
        self.proc.kill()
        self.proc.wait()
        self.log.close()


def tests_pass(names=(), least=0) -> None:
    """The project's own tests, `least`: how many there have to be."""
    r = subprocess.run([sys.executable, "-m", "unittest", *(names or ("discover", "-s", "tests"))], cwd=ROOT, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=90, env={k: v for k, v in os.environ.items() if k not in ("PORT", "SHOP_DB")})
    assert r.returncode == 0, r.stderr[-250:]
    count = int(r.stderr.rsplit("Ran ", 1)[1].split()[0])
    assert count >= least, f"only {count} tests are left"
