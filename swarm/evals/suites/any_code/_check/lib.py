"""Helps the checks: runs the program the way a user would, and says PASS or FAIL for each point."""

import os
import subprocess
import sys
import tempfile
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


def run(*args, cwd=ROOT, timeout=60, env=None, stdin=None):
    r = subprocess.run([str(a) for a in args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                       env={**os.environ, "PYTHONIOENCODING": "utf-8", **(env or {})}, input=stdin)
    return r.returncode, r.stdout, r.stderr


def folder() -> Path:
    return Path(tempfile.mkdtemp(prefix="swax-check-"))


def tests_pass(least=0) -> None:
    code, _, err = run(sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", ".", timeout=90)
    assert code == 0, err[-250:]
    count = int(err.rsplit("Ran ", 1)[1].split()[0])
    assert count >= least, f"only {count} tests are left"
