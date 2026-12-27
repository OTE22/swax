"""Tells the door computer of the studio that a room is taken. It speaks plain text: one line there, one answer back, then it hangs up."""

import socket


def tell(host: str, port: int, line: str) -> str:
    """The answer of the door computer, or "" if it can't be reached."""
    try:
        with socket.create_connection((host, port), timeout=5) as s:
            s.sendall(line.encode() + b"\n")
            answer = b""
            while True:
                part = s.recv(1024)
                if not part:
                    break
                answer += part
            return answer.decode().strip()
    except OSError:
        return ""
