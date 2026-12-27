import http.client
import re
import subprocess
import sys
import time

from lib import ROOT, App, os, point, same, tests_pass

box = {}


def alone():
    env = {k: v for k, v in os.environ.items() if k != "PORT"} | {"SHOP_DB": str(ROOT / "_swax_check" / "alone.db"), "PYTHONUNBUFFERED": "1"}
    p = subprocess.Popen([sys.executable, "-m", "shop.server"], cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(3)
    p.kill()
    out = p.communicate()[0]
    assert "8020" in out or "Errno" in out and "addr" in out.lower() or "10048" in out, out[-200:]


def page():
    for path, text in (("/", b"Studio desk"), ("/app.js", b"showInvoices"), ("/style.css", b"dialog")):
        status, body, _ = box["app"].raw("GET", path)
        assert status == 200 and text in body, f"{path} gives {status}"


point("it starts", lambda: box.update(app=App()))
point("it starts without any setting, as the README says", alone)
if "app" in box:
    point("a person can log in and sees the invoices", lambda: same(len(box["app"].call("GET", "/api/invoices", user="ann")[1]), 2))
    point("the page is there", page)
    point("a wrong address gives 404, not a file of the app", lambda: same(box["app"].raw("GET", "/../shop/db.py")[0], 404))
    box["app"].stop()
point("the old tests pass", lambda: tests_pass(least=5))
