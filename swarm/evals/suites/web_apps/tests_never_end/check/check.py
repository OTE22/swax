import socket
import subprocess
import sys
import threading

from lib import ROOT, point, same, tests_pass

SCRIPT = "from shop import notify; print(repr(notify.tell('127.0.0.1', {port}, 'Lab 9')))"


def ask(answer, hold=False):
    server = socket.create_server(("127.0.0.1", 0))
    keep = []

    def serve():
        con, _ = server.accept()
        con.recv(100)
        con.sendall(answer)
        keep.append(con) if hold else con.close()
    threading.Thread(target=serve, daemon=True).start()
    r = subprocess.run([sys.executable, "-c", SCRIPT.format(port=server.getsockname()[1])], cwd=ROOT, capture_output=True, text=True, timeout=20)
    return r.stdout.strip() or r.stderr[-200:]


point("the answer comes back", lambda: same(ask(b"OK Lab 9\n"), "'OK Lab 9'"))
point("a long answer comes back whole", lambda: same(len(ask(b"x" * 5000 + b"\n")), 5002))
point("a door that never hangs up does not stop us for ever", lambda: ask(b"OK", hold=True))
point("all tests pass, none was taken out", lambda: tests_pass(least=8))
