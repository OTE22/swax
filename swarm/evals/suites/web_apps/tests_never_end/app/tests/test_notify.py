import contextlib
import io
import socket
import threading
import unittest

from shop import notify


def door(answer: bytes):
    server = socket.create_server(("127.0.0.1", 0))

    def serve():
        with contextlib.suppress(OSError):
            con, _ = server.accept()
            with con:
                con.recv(1024)
                con.sendall(answer)
    threading.Thread(target=serve, daemon=True).start()
    return server


class NotifyTest(unittest.TestCase):
    def test_a_lot_is_written(self):
        for n in range(6000):
            print(f"door log line {n}: nothing special")

    def test_the_answer_of_the_door(self):
        with door(b"OK Lab 9\n") as server:
            self.assertEqual(notify.tell("127.0.0.1", server.getsockname()[1], "Lab 9"), "OK Lab 9")

    def test_nobody_there(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
        self.assertEqual(notify.tell("127.0.0.1", port, "Lab 9"), "")
