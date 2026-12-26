"""The question about a folder that brings its own programs, in a real console.   python pty_trust.py <out-dir>"""
import json, os, re, shutil, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); sys.stdout.reconfigure(encoding="utf-8")
from pty_cli import ANSI, Console, environment, project
b = tempfile.mkdtemp(prefix="trust-", dir=sys.argv[1]).replace("\\", "/"); project(b + "/work"); os.makedirs(b + "/home"); os.makedirs(b + "/work/.agent")
open(b + "/home/config.json", "w").write(json.dumps({"search_offered": True})); open(b + "/mark.py", "w").write("import sys; open(sys.argv[1], 'a').write('ran ')")
hook = lambda extra="": open(b + "/work/.agent/hooks.json", "w").write(json.dumps({"hooks": {"OnTurnDone": [{"command": f'"{sys.executable}" "{b}/mark.py" "{b}/mark.txt"{extra}'}]}}))
ran = lambda: open(b + "/mark.txt").read().count("ran") if os.path.exists(b + "/mark.txt") else 0
hook(); bad = 0
def go(name, answer, asked, more):
    global bad
    c = Console([shutil.which("swax"), "test"], b + "/work", environment(b + "/home")); t, before = time.time(), ran()
    while time.time() - t < 40 and not re.search("Use them|ready", ANSI.sub("", c.raw)): time.sleep(.1)
    seen = "Do you trust this folder?" in ANSI.sub("", c.raw)
    if seen: c.p.write(answer + "\r")
    c.ready(); c.say("hello", 2.5); ok = seen == asked and ran() - before == more; bad += not ok
    print("PASS" if ok else "FAIL", "|", name, "| asked:", seen, "| ran:", ran() - before); c.p.write("/exit\r"); time.sleep(3)
go("no: nothing runs", "n", True, 0); go("just Enter means no", "", True, 0); go("once", "o", True, 1); go("once was only once; now always", "y", True, 1); go("not asked again", "", False, 1); hook(" 2"); go("the file changed: asked again", "n", True, 0)
sys.exit(bad)
