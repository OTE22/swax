"""A language server for the tests: lays out by brackets, and finds the word BAD (an error), META (a missing package) and WARN."""

import json
import re
import sys

texts = {}
QUIET = "--dies" in sys.argv


def send(m):
    data = json.dumps({"jsonrpc": "2.0", **m}).encode()
    sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(data) + data)
    sys.stdout.buffer.flush()


def laid_out(text, size):
    out, depth = [], 0
    for row in text.split("\n"):
        row = row.strip()
        depth -= row.startswith("}")
        out.append(" " * size * depth + row if row else "")
        depth += row.endswith("{")
    return out


def problems(text):
    found = []
    for n, row in enumerate(text.split("\n")):
        for word, severity, code, said in (("BAD", 1, 1005, "'}' expected."), ("TYPE", 1, 2322, "Type 'string' is not assignable to type 'number'."),
                                           ("MISS", 1, 2307, "Cannot find module 'x'."), ("STYLE", 2, 7, "Prefer const.")):
            if word in row:
                at = row.index(word)
                found.append({"range": {"start": {"line": n, "character": at}, "end": {"line": n, "character": at + 1}}, "severity": severity, "code": code, "message": said, "source": "fake"})
    return found


while True:
    size = 0
    while (line := sys.stdin.buffer.readline()) not in (b"\r\n", b""):
        if m := re.match(rb"content-length: (\d+)", line, re.I):
            size = int(m[1])
    if not size or QUIET:
        break
    m = json.loads(sys.stdin.buffer.read(size))
    p, method = m.get("params") or {}, m.get("method")
    if method == "initialize":
        send({"id": 77, "method": "workspace/configuration", "params": {"items": [{"section": "a"}]}})
        send({"id": m["id"], "result": {"capabilities": {"documentFormattingProvider": True, "documentRangeFormattingProvider": True}}})
    elif method in ("textDocument/didOpen", "textDocument/didChange"):
        doc = p["textDocument"]
        texts[doc["uri"]] = doc["text"] if "text" in doc else p["contentChanges"][0]["text"]
        send({"method": "textDocument/publishDiagnostics", "params": {"uri": doc["uri"].replace(":/", "%3A/").replace("file%3A", "file:"), "version": doc["version"], "diagnostics": problems(texts[doc["uri"]])}})
    elif method in ("textDocument/formatting", "textDocument/rangeFormatting"):
        old = texts[p["textDocument"]["uri"]].split("\n")
        new = laid_out("\n".join(old), p["options"]["tabSize"])
        a, b = (p["range"]["start"]["line"], p["range"]["end"]["line"]) if "range" in p else (0, len(old) - 1)
        send({"id": m["id"], "result": [{"range": {"start": {"line": n, "character": 0}, "end": {"line": n, "character": len(old[n].encode("utf-16-le")) // 2}}, "newText": new[n]}
                                        for n in range(a, b + 1) if new[n] != old[n]]})
    elif "id" in m and method:
        send({"id": m["id"], "result": None})
