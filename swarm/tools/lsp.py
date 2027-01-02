"""Language servers (LSP): what swax writes is laid out and checked before anything is run.

In VS Code the editor's own servers and formatters do it (cli/acp.py). Here is the same for the terminal, and for languages
the editor has nothing for: servers that are on this computer are started when a file of their language is edited, and stay for
the next edits. Without a server the language's own formatter and syntax check are used (gofmt, rustfmt, node --check ...).

Only servers from the PATH or from ~/.swax/servers are started, never one that lies in the project: that would run a stranger's code.
"""

from __future__ import annotations

import ast
import atexit
import contextvars
import difflib
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MOST_TEXT = 400_000             # characters: larger files are made by programs
SOON = 1.5                      # seconds an edit waits for a server that is still starting; what it finds later is told later
START = 12.0                    # seconds a server has to start
IDLE = 15 * 60                  # seconds without an edit: then a server is stopped
# A warning that is about code that can't work, not about its style (the same as vscode/src/problems.js)
_BROKEN = re.compile(r"undefined|not defined|unbound|could not be resolved|unresolved|cannot find|can't find|attribute|no exported member|indent|unreachable", re.I)
_MISSING = re.compile(r"cannot find module|could not be resolved|unresolved import|declaration file|no required module|can't find crate|file not found|cannot find type definition|unresolved extern crate|"
                      r"could not import|unresolved module|failed to resolve|no such file or directory", re.I)
_SYNTAX = re.compile(r"syntax|indent|unterminated|unclosed|unbalanced|expected|unexpected token|invalid character|was never closed|not closed", re.I)
OURS = {".json", ".jsonc", ".py", ".pyi", ".yml", ".yaml", ".toml", ".html", ".htm"}         # what tools/local.py and json_lines look at without any program
COMPILED = {".rs", ".go", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".java", ".kt", ".cs", ".swift", ".zig", ".scala", ".dart"}


@dataclass(frozen=True)
class Server:
    name: str
    command: tuple[str, ...]
    kinds: dict[str, str] = field(hash=False)               # suffix -> the name LSP has for the language
    get: str = ""                                           # how to install it
    options: Any = field(default=None, hash=False)          # initializationOptions
    settings: Any = field(default=None, hash=False)         # what it gets when it asks for its configuration
    runs_project: bool = False                              # opening a project may run code of that project


_PY = {".py": "python", ".pyi": "python"}
_JS = {".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascriptreact", ".ts": "typescript", ".mts": "typescript", ".cts": "typescript", ".tsx": "typescriptreact"}
_C = {".c": "c", ".h": "c", ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hh": "cpp", ".m": "objective-c"}
_RUST = {"cargo": {"buildScripts": {"enable": False}}, "procMacro": {"enable": False}, "checkOnSave": False, "cachePriming": {"enable": False}}

# For each group the first one that is on this computer is used.
GROUPS: tuple[tuple[Server, ...], ...] = (
    (Server("ruff", ("ruff", "server"), _PY, "pip:ruff"),),
    (Server("basedpyright", ("basedpyright-langserver", "--stdio"), _PY, "npm:basedpyright"), Server("pyright", ("pyright-langserver", "--stdio"), _PY, "npm:pyright"),
     Server("pylsp", ("pylsp",), _PY, "pip:python-lsp-server")),
    (Server("typescript", ("typescript-language-server", "--stdio"), _JS, "npm:typescript-language-server typescript@5"),),
    (Server("html", ("vscode-html-language-server", "--stdio"), {".html": "html", ".htm": "html"}, "npm:vscode-langservers-extracted", {"provideFormatter": True}),),
    (Server("css", ("vscode-css-language-server", "--stdio"), {".css": "css", ".scss": "scss", ".less": "less"}, "npm:vscode-langservers-extracted", {"provideFormatter": True}),),
    (Server("json", ("vscode-json-language-server", "--stdio"), {".json": "json", ".jsonc": "jsonc"}, "npm:vscode-langservers-extracted", None, {"json": {"validate": {"enable": True}}}),),
    (Server("yaml", ("yaml-language-server", "--stdio"), {".yml": "yaml", ".yaml": "yaml"}, "npm:yaml-language-server", None,
            {"yaml": {"format": {"enable": True}, "schemaStore": {"enable": False}, "validate": True}}),),
    (Server("vue", ("vue-language-server", "--stdio"), {".vue": "vue"}, "npm:@vue/language-server"),),
    (Server("svelte", ("svelteserver", "--stdio"), {".svelte": "svelte"}, "npm:svelte-language-server", runs_project=True),),          # svelte.config.js
    (Server("astro", ("astro-ls", "--stdio"), {".astro": "astro"}, "npm:@astrojs/language-server"),),
    (Server("bash", ("bash-language-server", "start"), {".sh": "shellscript", ".bash": "shellscript"}, "npm:bash-language-server"),),
    (Server("docker", ("docker-langserver", "--stdio"), {".dockerfile": "dockerfile"}, "npm:dockerfile-language-server-nodejs"),),
    (Server("php", ("intelephense", "--stdio"), {".php": "php"}, "npm:intelephense"), Server("phpactor", ("phpactor", "language-server"), {".php": "php"})),
    (Server("clangd", ("clangd", "--background-index=false", "--log=error"), _C, "pip:clangd"),),
    (Server("rust-analyzer", ("rust-analyzer",), {".rs": "rust"}, "rustup component add rust-analyzer", _RUST, {"rust-analyzer": _RUST}, runs_project=True),),
    (Server("gopls", ("gopls",), {".go": "go"}, "go install golang.org/x/tools/gopls@latest", runs_project=True),),
    (Server("java", ("jdtls",), {".java": "java"}, "https://github.com/eclipse-jdtls/eclipse.jdt.ls", runs_project=True),),
    (Server("kotlin", ("kotlin-language-server",), {".kt": "kotlin", ".kts": "kotlin"}, "https://github.com/fwcd/kotlin-language-server", runs_project=True),),
    (Server("csharp", ("csharp-ls",), {".cs": "csharp"}, "dotnet tool install -g csharp-ls", runs_project=True),),
    (Server("ruby", ("ruby-lsp",), {".rb": "ruby"}, "gem install ruby-lsp", runs_project=True), Server("solargraph", ("solargraph", "stdio"), {".rb": "ruby"}, "gem install solargraph")),
    (Server("lua", ("lua-language-server",), {".lua": "lua"}, "https://luals.github.io"),),
    (Server("swift", ("sourcekit-lsp",), {".swift": "swift"}, "it comes with Swift", runs_project=True),),
    (Server("dart", ("dart", "language-server"), {".dart": "dart"}, "it comes with Dart", runs_project=True),),          # plugins named in analysis_options.yaml
    (Server("zig", ("zls",), {".zig": "zig"}, "https://github.com/zigtools/zls", runs_project=True),),
    (Server("elixir", ("elixir-ls",), {".ex": "elixir", ".exs": "elixir"}, "https://github.com/elixir-lsp/elixir-ls", runs_project=True),),
    (Server("haskell", ("haskell-language-server-wrapper", "--lsp"), {".hs": "haskell"}, "ghcup install hls", runs_project=True),),
    (Server("scala", ("metals",), {".scala": "scala"}, "https://scalameta.org/metals", runs_project=True),),
    (Server("ocaml", ("ocamllsp",), {".ml": "ocaml", ".mli": "ocaml.interface"}, "opam install ocaml-lsp-server"),),
    (Server("terraform", ("terraform-ls", "serve"), {".tf": "terraform"}, "https://github.com/hashicorp/terraform-ls"),),
    (Server("toml", ("taplo", "lsp", "stdio"), {".toml": "toml"}, "cargo install taplo-cli --features lsp"),),
)
SERVERS = {s.name: s for group in GROUPS for s in group}
KINDS = {suffix: kind for s in SERVERS.values() for suffix, kind in s.kinds.items()}

# Without a server: programs that read the text from stdin and write it back in order. They are started outside of the project.
_FORMATTERS: dict[str, tuple[tuple[str, ...], ...]] = {
    ".rs": (("rustfmt", "--edition", "2021", "--emit", "stdout"),), ".go": (("gofmt",),), ".sh": (("shfmt", "-"),), ".bash": (("shfmt", "-"),), ".zig": (("zig", "fmt", "--stdin"),),
    ".tf": (("terraform", "fmt", "-"),), ".py": (("black", "-q", "-"),), **{x: (("clang-format", "--assume-filename=a" + x),) for x in (".c", ".h", ".cc", ".cpp", ".cxx", ".hpp")}}
# ... and programs that only read a file and say where its form is wrong. None of them runs it.
_READERS: dict[str, tuple[str, ...]] = {".js": ("node", "--check"), ".mjs": ("node", "--check"), ".cjs": ("node", "--check"), ".php": ("php", "-l"), ".rb": ("ruby", "-c"),
                                        ".go": ("gofmt", "-e", "-l"), ".sh": ("bash", "-n"), ".bash": ("bash", "-n"), ".lua": ("luac", "-p"), ".swift": ("swiftc", "-parse"),
                                        ".rs": ("rustfmt", "--edition", "2021", "--emit", "stdout"), ".c": ("gcc", "-fsyntax-only"), **dict.fromkeys((".cc", ".cpp", ".cxx"), ("g++", "-fsyntax-only"))}


@dataclass(frozen=True)
class Problem:
    line: int
    text: str
    error: bool = True
    source: str = ""
    code: str = ""

    def __str__(self) -> str:
        return f"line {self.line}: {'error' if self.error else 'warning'}: {self.text}{f' ({self.source})' if self.source else ''}"

    def stops(self, suffix: str) -> bool:
        """Running the program can only fail with this in it. A package that is not installed yet is no such thing."""
        if not self.error or _MISSING.search(self.text):
            return False
        if suffix in COMPILED:
            return True
        if suffix in _JS:
            return bool(re.fullmatch(r"1\d{3}", self.code)) or not self.code and bool(_SYNTAX.search(self.text))
        return bool(_SYNTAX.search(f"{self.code} {self.text}"))


def missing(text: str) -> bool:
    """It misses a package or a header, which most often only means that the server does not know where they are."""
    return bool(_MISSING.search(text))


def own_folder() -> Path:
    from swarm import paths
    return paths.swax_home() / "servers"


def find(program: str) -> str | None:
    """On the PATH, or among those /lsp has installed. Never in the project."""
    own = own_folder()
    places = [str(own / "npm" / "node_modules" / ".bin"), str(own / "py" / ("Scripts" if os.name == "nt" else "bin"))]
    found = shutil.which(program, path=os.pathsep.join(places)) or shutil.which(program)
    if found is None:
        return None
    if program == "rust-analyzer" and Path(found).parent.name == "bin" and Path(found).parent.parent.name == ".cargo":     # rustup puts a stand-in there that only says that it is missing
        if not any((Path.home() / ".rustup" / "toolchains").glob("*/bin/rust-analyzer*")):
            return None
    from swarm import workspace
    root = Path(workspace.current().root).resolve()
    return None if Path(found).resolve().is_relative_to(root) and not Path(found).resolve().is_relative_to(own) else found


def servers_for(suffix: str) -> list[Server]:
    return [s for group in GROUPS if suffix in group[0].kinds and (s := next((s for s in group if find(s.command[0])), None))]


# ------------------------------------------------------------------ one server ---


class Gone(RuntimeError):
    """The server does not answer any more."""


_NONSENSE = (KeyError, TypeError, AttributeError, ValueError, IndexError)       # an answer that is none: an edit must not fail because of it


class Client:
    """Talks to one server over stdin and stdout. Threads, so that it lives longer than one event loop."""

    def __init__(self, server: Server, root: Path) -> None:
        from swarm.security.sandbox import scrub_env
        from swarm.tools.processes import make_job
        self.server, self.root = server, root
        self.used = time.monotonic()
        self.lock, self.using, self.news = threading.Lock(), threading.RLock(), threading.Condition()
        self.answers: dict[int, dict] = {}
        self.said: dict[str, tuple[float, list]] = {}       # uri -> when, diagnostics
        self.versions: dict[str, int] = {}
        self.n, self.ready, self.dead = 0, True, False
        self.can: dict[str, Any] = {}
        env = scrub_env() | {"GOTOOLCHAIN": "local", "GOFLAGS": "-mod=readonly"}
        self.proc = subprocess.Popen([str(find(server.command[0])), *server.command[1:]], cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, **({"creationflags": 0x08000000} if os.name == "nt" else {"start_new_session": True}))
        self._job = make_job(self.proc)
        threading.Thread(target=self._read, name=f"lsp-{server.name}", daemon=True).start()

    def begin(self, limit: float) -> None:
        folder = {"uri": self.root.as_uri(), "name": self.root.name}
        text = {"synchronization": {"didSave": True}, "publishDiagnostics": {"versionSupport": True}, "formatting": {"dynamicRegistration": self.server.name == "yaml"}, "rangeFormatting": {}, "diagnostic": {}}
        options = self.server.options
        if self.server.name == "typescript":                # its own compiler, not the one of the project: that one is a stranger's code
            lib = _typescript(str(find(self.server.command[0])))
            options = {"disableAutomaticTypingAcquisition": True, **({"tsserver": {"path": lib}} if lib else {})}
        if self.server.name == "rust-analyzer":
            self.ready = False
        got = self.ask("initialize", {"processId": os.getpid(), "rootUri": folder["uri"], "workspaceFolders": [folder], "initializationOptions": options,
                                      "capabilities": {"textDocument": text, "workspace": {"configuration": True, "workspaceFolders": True}, "window": {"workDoneProgress": True},
                                                       "general": {"positionEncodings": ["utf-16"]}, "experimental": {"serverStatusNotification": True}}}, limit)
        can = got.get("capabilities") if isinstance(got, dict) else None
        self.can = can if isinstance(can, dict) else {}
        self.tell("initialized", {})
        if self.server.settings is not None:
            self.tell("workspace/didChangeConfiguration", {"settings": self.server.settings})
        if self.server.name == "yaml":                      # it says only now that it can lay out
            self._until(lambda: bool(self.can.get("documentFormattingProvider")), 2.0)

    # ---- the wire

    def _read(self) -> None:
        out = self.proc.stdout
        try:
            while True:
                length = 0
                while (line := out.readline()) not in (b"\r\n", b"\n"):
                    if not line:
                        return
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":")[1])
                message = json.loads(out.read(length))
                try:
                    self._heard(message)
                except (AttributeError, KeyError, TypeError):   # no message: the next one may be
                    continue
        except (OSError, ValueError, Gone, RecursionError):     # it has ended, or what it writes can't be read any more
            return
        finally:
            with self.news:
                self.dead = True
                self.news.notify_all()

    def _heard(self, m: dict) -> None:
        if "method" in m and "id" in m:                     # it asks us
            asked, answer = m["method"], None
            if asked == "workspace/configuration":
                answer = [self._setting(str(i.get("section") or "")) for i in m["params"].get("items", [])]
            elif asked == "workspace/workspaceFolders":
                answer = [{"uri": self.root.as_uri(), "name": self.root.name}]
            elif asked == "client/registerCapability":
                with self.news:
                    for one in m["params"].get("registrations", []):
                        if one.get("method") == "textDocument/formatting":
                            self.can["documentFormattingProvider"] = True
                    self.news.notify_all()
            self._send({"id": m["id"], "result": answer})
            return
        with self.news:
            if "method" not in m:
                self.answers[m.get("id")] = m
            elif m["method"] == "textDocument/publishDiagnostics":
                p = m["params"]
                if p.get("version") is None or p["version"] >= self.versions.get(_key(p["uri"]), 0):
                    self.said[_key(p["uri"])] = (time.monotonic(), p.get("diagnostics") or [])
            elif m["method"] == "experimental/serverStatus":
                self.ready = bool(m["params"].get("quiescent", True))
            else:
                return
            self.news.notify_all()

    def _setting(self, section: str) -> Any:
        if section.startswith("python"):                    # pyright: the packages of the project
            python = next((p for p in (self.root / ".venv" / "Scripts" / "python.exe", self.root / ".venv" / "bin" / "python") if p.is_file()), None)
            return {"pythonPath": str(python)} if python and section == "python" else {}
        value = self.server.settings
        for part in section.split(".") if section else []:
            value = value.get(part) if isinstance(value, dict) else None
        return value

    def _send(self, m: dict) -> None:
        data = json.dumps({"jsonrpc": "2.0", **m}).encode()
        try:
            with self.lock:
                self.proc.stdin.write(b"Content-Length: %d\r\n\r\n" % len(data) + data)
                self.proc.stdin.flush()
        except (OSError, ValueError) as exc:
            self.dead = True
            raise Gone(self.server.name) from exc

    def tell(self, method: str, params: dict) -> None:
        self._send({"method": method, "params": params})

    def ask(self, method: str, params: dict, limit: float, nothing: Any = None) -> Any:
        """Its answer. None: it reports an error. `nothing`: what an empty answer without an error stands for."""
        with self.news:
            self.n += 1
            mine = self.n
        self._send({"id": mine, "method": method, "params": params})
        if not self._until(lambda: mine in self.answers, limit):
            raise Gone(f"{self.server.name}: {method}")
        answer = self.answers.pop(mine)
        if "error" in answer:
            return None
        return nothing if (result := answer.get("result")) is None else result

    def _until(self, good: Callable[[], bool], limit: float) -> bool:
        end = time.monotonic() + limit
        with self.news:
            while not good():
                if self.dead or (left := end - time.monotonic()) <= 0:
                    return False
                self.news.wait(left)
        return True

    # ---- a file

    def show(self, file: Path, text: str) -> str:
        """The server gets the text as it is now."""
        uri = file.as_uri()
        key = _key(uri)
        with self.news:
            version = self.versions[key] = self.versions.get(key, 0) + 1
            self.said.pop(key, None)
        if version == 1:
            self.tell("textDocument/didOpen", {"textDocument": {"uri": uri, "languageId": self.server.kinds[file.suffix.lower()], "version": 1, "text": text}})
        else:
            self.tell("textDocument/didChange", {"textDocument": {"uri": uri, "version": version}, "contentChanges": [{"text": text}]})
        return uri

    def close(self, file: Path) -> None:
        uri = file.as_uri()
        if self.versions.pop(_key(uri), None):
            self.tell("textDocument/didClose", {"textDocument": {"uri": uri}})

    def format(self, file: Path, text: str, lines: list[tuple[int, int]] | None, options: dict, limit: float) -> str | None:
        """The text laid out, all of it or only the `lines` (from, to; the first line is 0). None: it can't."""
        if not self.can.get("documentFormattingProvider" if lines is None else "documentRangeFormattingProvider"):
            return None
        uri = self.show(file, text)
        if lines is None:
            edits = self.ask("textDocument/formatting", {"textDocument": {"uri": uri}, "options": options}, limit, nothing=[])        # ruff says null when all is well
            return None if edits is None else apply(text, edits)
        for a, b in sorted(lines, reverse=True):            # from below, so that the numbers above stay right
            rows = text.split("\n")
            b = min(b, len(rows) - 1)
            where = {"start": {"line": min(a, b), "character": 0}, "end": {"line": b, "character": _units(rows[b])}}
            edits = self.ask("textDocument/rangeFormatting", {"textDocument": {"uri": uri}, "range": where, "options": options}, limit)
            if edits:
                text = apply(text, edits)
                self.show(file, text)
        return text

    def problems(self, file: Path, text: str, limit: float) -> list[Problem]:
        if not self._until(lambda: self.ready, limit * 4):
            return []
        uri = self.show(file, text)
        self.tell("textDocument/didSave", {"textDocument": {"uri": uri}})
        if self.can.get("diagnosticProvider"):
            got = self.ask("textDocument/diagnostic", {"textDocument": {"uri": uri}}, limit)
            found = got.get("items") if isinstance(got, dict) else []
        else:
            key = _key(uri)
            if not self._until(lambda: key in self.said, limit):
                return []
            while time.monotonic() - self.said.get(key, (0, []))[0] < 0.35 and not self.dead:      # some send the form first and the names a moment later
                time.sleep(0.05)
            found = self.said.get(key, (0, []))[1]
        out = []
        for d in found if isinstance(found, list) else []:
            try:
                line = max(0, int(d["range"]["start"]["line"])) + 1
            except (KeyError, TypeError, ValueError):
                continue                                        # it does not say where: of no use
            words, code = " ".join(str(d.get("message", "")).split())[:240], d.get("code")
            code = str(code.get("value") if isinstance(code, dict) else code if code is not None else "")
            error = d.get("severity", 1) == 1
            if error or d.get("severity") == 2 and _BROKEN.search(f"{code} {words}"):
                out.append(Problem(line, words, error, str(d.get("source") or self.server.name)[:40], code))
        return sorted(out, key=lambda p: (not p.error, p.line))

    def stop(self) -> None:
        self.dead = True
        try:
            self.proc.kill()
        except OSError:
            pass


def _key(uri: str) -> str:
    """Servers write the same file in several ways: file:///C%3A/x, file:///c:/x."""
    from urllib.parse import unquote
    name = unquote(uri)
    return name.lower() if os.name == "nt" else name


def _typescript(server: str) -> str:
    """The compiler that was installed next to the server."""
    here = Path(server).resolve()
    for folder in (here.parent, here.parent.parent, *here.parents):
        for inside in ("typescript/lib", "node_modules/typescript/lib", "lib/node_modules/typescript/lib"):
            if (folder / inside / "tsserver.js").is_file():
                return str(folder / inside)
    return ""


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def apply(text: str, edits: Iterable[dict]) -> str:
    """The text with the changes of a server in it. Its columns count UTF-16 units."""
    rows, starts, at = text.split("\n"), [], 0
    for row in rows:
        starts.append(at)
        at += len(row) + 1

    def place(p: dict) -> int:
        if p["line"] < 0 or p["character"] < 0:
            raise ValueError("no place in this text")
        if p["line"] >= len(rows):
            return len(text)
        row = rows[p["line"]]
        return starts[p["line"]] + len(row.encode("utf-16-le")[: p["character"] * 2].decode("utf-16-le", "ignore"))
    for a, b, new in sorted(((place(e["range"]["start"]), place(e["range"]["end"]), e["newText"]) for e in edits), key=lambda x: x[:2], reverse=True):
        text = text[:a] + new.replace("\r\n", "\n") + text[b:]
    return text


# ------------------------------------------------------------- all servers ---

_running: dict[tuple[str, Path], Client] = {}
_failed: dict[tuple[str, Path], int] = {}
_guard = threading.Lock()                                   # for the two above
_starting: dict[tuple[str, Path], threading.Lock] = {}      # one server is started once, different ones at the same time


def _client(server: Server, root: Path, limit: float) -> Client | None:
    key = (server.name, root)
    with _guard:
        for k, c in list(_running.items()):
            if c.dead or time.monotonic() - c.used > IDLE:
                c.stop()
                del _running[k]
        mine = _starting.setdefault(key, threading.Lock())
    with mine:
        with _guard:
            if (c := _running.get(key)) is not None:
                c.used = time.monotonic()
                return c
            if _failed.get(key, 0) >= 2:                    # it does not work here: don't wait for it at each edit
                return None
        c = None
        try:
            c = Client(server, root)
            c.begin(limit)
        except (Gone, OSError, *_NONSENSE):
            if c is not None:
                c.stop()
            with _guard:
                _failed[key] = _failed.get(key, 0) + 1
            return None
        with _guard:
            _running[key] = c
        return c


def running(server: Server, root: Path) -> bool:
    """Is it there, so that it answers soon? One that does not work here is not waited for either."""
    with _guard:
        c = _running.get((server.name, Path(root)))
        return c is not None and not c.dead or _failed.get((server.name, Path(root)), 0) >= 2


@atexit.register
def stop_all() -> None:
    with _guard:
        for c in _running.values():
            c.stop()
        _running.clear()
        _failed.clear()


def on() -> bool:
    return os.environ.get("SWAX_LSP", "").strip().lower() not in ("0", "off", "no")


# --------------------------------------------------------- layout of a project ---


def indentation(root: Path, file: Path, text: str) -> dict[str, Any]:
    """What a formatter is told: .editorconfig, else the file itself, else the files next to it, else what the language does."""
    out: dict[str, Any] = {"tabSize": 4 if file.suffix.lower() in {*_PY, *_C, ".rs", ".java", ".cs", ".kt", ".php", ".go", ".swift"} else 2, "insertSpaces": file.suffix.lower() != ".go",
                           "trimTrailingWhitespace": True, "insertFinalNewline": True}
    for sample in (text, *(_read(f) for f in neighbours(root, file, 2))):
        steps = [m[1] for m in re.finditer(r"^([ \t]+)\S", sample, re.M)][:400]
        if len(steps) >= 3 or steps and sample is not text:
            tabs = sum(s[0] == "\t" for s in steps) * 2 > len(steps)
            widths = [len(s) for s in steps if s[0] == " "]
            out.update(insertSpaces=not tabs, **({} if tabs or not widths else {"tabSize": 2 if any(w % 4 == 2 for w in widths) else 4 if min(widths) >= 3 else 2}))
            break
    for name, value in _editorconfig(root, file).items():
        if name == "indent_style":
            out["insertSpaces"] = value != "tab"
        elif name in ("indent_size", "tab_width") and value.isdecimal():
            out["tabSize"] = int(value)
    return out


def _editorconfig(root: Path, file: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    folders = [f for f in (file.parent, *file.parent.parents) if f == root or root in f.parents]
    for folder in reversed(folders):
        here: dict[str, str] | None = None
        for line in _read(folder / ".editorconfig").splitlines():
            line = line.strip()
            if line.startswith("[") and line.endswith("]"):
                names = [line[1:-1]]
                while (m := next((re.search(r"\{([^{}]*,[^{}]*)\}", n) for n in names if re.search(r"\{([^{}]*,[^{}]*)\}", n)), None)):
                    names = [n.replace(m[0], one.strip()) for n in names for one in m[1].split(",")]
                here = found if any(fnmatch.fnmatch(file.name, n.rsplit("/", 1)[-1]) for n in names) else None
            elif "=" in line and here is not None and line[0] not in "#;":
                name, _, value = line.partition("=")
                here[name.strip().lower()] = value.strip().lower()
    return found


def _read(file: Path) -> str:
    try:
        return file.read_text(encoding="utf-8").replace("\r\n", "\n") if file.is_file() and file.stat().st_size < 80_000 else ""
    except (OSError, UnicodeDecodeError):
        return ""


def neighbours(root: Path, file: Path, most: int = 3) -> list[Path]:
    """Other files of the same kind, the nearest first."""
    from swarm.tools.search import SKIP_DIRS
    out: list[Path] = []
    seen = 0
    level = [file.parent, *[p for p in file.parent.parents if p == root or root in p.parents]]
    for folder in level:
        todo = [folder]
        while todo and len(out) < most and seen < 1500:
            try:
                inside = sorted(todo.pop(0).iterdir())
            except OSError:
                continue
            seen += len(inside)
            out += [f for f in inside if f.suffix.lower() == file.suffix.lower() and f != file and f not in out and f.is_file() and 40 < f.stat().st_size < 80_000]
            todo += [f for f in inside if f.is_dir() and f.name not in SKIP_DIRS and not f.name.startswith(".")]
        if len(out) >= most:
            break
    return out[:most]


Format = Callable[[Path, str, "list[tuple[int, int]] | None"], "tuple[str, str] | None"]        # -> the text laid out, by whom


def lay_out(root: Path, file: Path, before: str | None, text: str, form: Format, *, mine: frozenset[Path] = frozenset()) -> tuple[str, str]:
    """The text as the formatter of the project writes it, and who that is. ("", "") when nothing is to be done.

    A new file is laid out as a whole, of an old one only the lines that were changed. And only when the files of the project
    look the way this formatter writes them (or there are none yet): swax does not bring a style of its own into a project.
    `mine`: files that swax itself has written, they say nothing about the project."""
    whole = before is None or not before.strip()
    lines = None if whole else changed_lines(before, text)
    if lines == []:
        return "", ""
    got = form(file, text, lines)
    if got is None and lines is not None and (old := form(file, before, None)) is not None and old[0] == before:
        got = form(file, text, None)                        # it can't do parts, but the file was in order before
    if got is None or got[0] == text or not got[0].strip():
        return "", ""
    new, who = got
    if text.endswith("\n") and not new.endswith("\n"):
        new += "\n"
    if new == text:
        return "", ""
    if file.suffix.lower() in _PY and _meaning(new) != _meaning(text):
        return "", ""
    if _only_indented(text, new):                           # wrong indentation is wrong in every style
        return new, who
    samples = [(file, before)] if not whole else []
    samples += [(f, _read(f)) for f in neighbours(root, file) if f.resolve() not in mine]
    samples = [(f, t) for f, t in samples if t][:3]
    good = sum((r := form(f, t, None)) is not None and r[0] == t for f, t in samples)
    return (new, who) if good * 2 >= len(samples) else ("", "")


def json_lines(text: str, options: dict[str, Any], lines: list[tuple[int, int]] | None) -> str:
    """JSON with its lines where they are and each at its depth. Formatters pull a short list apart, one number on a line."""
    step = " " * int(options["tabSize"]) if options["insertSpaces"] else "\t"
    out, opened, comment = [], [], False                    # opened: how deep the line of each bracket is that is still open
    for n, row in enumerate(text.split("\n")):
        if comment:                                         # inside /* */ nothing is moved
            comment = "*/" not in row
            out.append(row)
            continue
        code = re.sub(r'"(?:[^"\\]|\\.)*"|//.*|/\*.*?\*/', "", row).strip()
        deep = opened[-1] + 1 if opened else 0
        for c in code:
            if c not in "]}":
                break
            deep = opened.pop() if opened else 0
        mine = step * deep + row.strip() if row.strip() else ""
        rest = code.lstrip("]}")
        for c in rest:
            if c in "[{":
                opened.append(deep)
            elif c in "]}":
                opened[-1:] = []
        comment = "/*" in rest
        out.append(mine if lines is None or any(a <= n <= b for a, b in lines) else row)
    return "\n".join(out)


def _meaning(text: str) -> str:
    try:
        return ast.dump(ast.parse(text))
    except (SyntaxError, ValueError, RecursionError):
        return "?" + text


def _only_indented(a: str, b: str) -> bool:
    return [x.strip() for x in a.split("\n") if x.strip()] == [x.strip() for x in b.split("\n") if x.strip()]


def changed_lines(before: str, now: str) -> list[tuple[int, int]]:
    out = []
    for kind, _, _, a, b in difflib.SequenceMatcher(None, before.split("\n"), now.split("\n"), autojunk=False).get_opcodes():
        if kind in ("replace", "insert") and b > a:
            out.append((a, b - 1))
    return out[:20]


def told(before: str, after: str, who: str) -> str:
    """What the model has to know: the file is not what it wrote."""
    diff = [x for x in difflib.unified_diff(before.split("\n"), after.split("\n"), lineterm="", n=0) if not x.startswith(("---", "+++"))]
    lines = sum(x[:1] == "+" for x in diff)
    if _only_indented(before, after):                       # old texts are found with other spaces at the start of a line too (str_replace)
        return f"\n[swax laid out the file with {who}: the indentation of {lines} line{'s' if lines != 1 else ''} is right now, the text is the same]"
    shown = "\n".join(x[:200] for x in diff[:24])
    more = "\n... read the file again before you edit these places" if len(diff) > 24 else ""
    return f"\n[swax laid out the file with {who}, {lines} line{'s' if lines != 1 else ''} changed:\n{shown}{more}]"


def once(found: list[Problem]) -> list[Problem]:
    """Two servers often find the same."""
    seen: set[tuple[int, str]] = set()
    return [p for p in found if not (key := (p.line, re.sub(r"\W", "", p.text.lower())[:18])) in seen and not seen.add(key)]


# ------------------------------------------------------------- without an editor ---


class Local:
    """Formatter and problems from the servers and programs of this computer."""

    def __init__(self, root: Path, may_run: Callable[[], bool] = lambda: True) -> None:
        self.root, self.may_run = Path(root).resolve(), may_run

    def _servers(self, suffix: str) -> list[Server]:
        return [s for s in servers_for(suffix) if not s.runs_project or self.may_run()]

    def form(self, file: Path, text: str, lines: list[tuple[int, int]] | None) -> tuple[str, str] | None:
        options = indentation(self.root, file, text)
        if file.suffix.lower() in (".json", ".jsonc"):
            return json_lines(text, options, lines), "swax"
        for server in self._servers(file.suffix.lower()):
            if (c := _client(server, self.root, START)) is None:
                continue
            try:
                with c.using:
                    new = c.format(file, text, lines, options, 6.0)
                if new is not None:
                    return new, c.server.name
            except (Gone, *_NONSENSE):
                continue
        return None if lines is not None else self._program(file, text)

    def _program(self, file: Path, text: str) -> tuple[str, str] | None:
        for command in _FORMATTERS.get(file.suffix.lower(), ()):
            if not (exe := find(command[0])):
                continue
            args, name = [exe, *command[1:]], command[0]
            if name == "rustfmt":
                own = next((f for f in (file.parent, *file.parent.parents) if (f == self.root or self.root in f.parents) and any((f / n).is_file() for n in ("rustfmt.toml", ".rustfmt.toml"))), None)
                args += ["--config-path", str(own)] if own else []
            if name == "clang-format":
                args[1] = f"--assume-filename={file}"
            r = _call(args, text)
            if r is not None and r.returncode == 0 and r.stdout.strip():
                return r.stdout.replace("\r\n", "\n"), name
        return None

    def warm(self, suffix: str) -> None:
        """Start the servers for such files in the background: the next edit then does not wait for them."""
        def start() -> None:
            for server in self._servers(suffix):
                threading.Thread(target=contextvars.copy_context().run, args=(_client, server, self.root, START), name=f"lsp-start-{server.name}", daemon=True).start()
        threading.Thread(target=contextvars.copy_context().run, args=(start,), name="lsp-warm", daemon=True).start()

    def problems(self, file: Path, text: str, only: Server | None = None) -> list[Problem]:
        """`only`: what this one server finds."""
        suffix = file.suffix.lower()

        def ask(server: Server) -> list[Problem] | None:
            try:
                if (c := _client(server, self.root, START)) is None:
                    return None
                with c.using:
                    return c.problems(file, text, 5.0)
            except (Gone, *_NONSENSE):
                return None
        servers = self._servers(suffix) if only is None else [only]
        answers = []
        if servers:
            with ThreadPoolExecutor(len(servers)) as pool:
                jobs = [pool.submit(contextvars.copy_context().run, ask, s) for s in servers]       # each knows which project is open: see find()
                answers = [a for a in (j.result() for j in jobs) if a is not None]
        found = [p for a in answers for p in a]
        if not answers and only is None and (command := _READERS.get(suffix)) and (exe := _reader(command[0])):
            r = _call([exe, *command[1:], str(file)], None)
            said = (r.stderr + "\n" + r.stdout) if r is not None and r.returncode else ""
            if said and (m := re.search(r"(?::|\bline )(\d+)", said)):
                words = next((x.strip() for x in said.splitlines() if re.search(r"error|expected|unexpected|unterminated", x, re.I)), said.strip().splitlines()[0])
                words = re.sub(r"^.*?" + re.escape(file.name) + r"[:\s]*(?:line )?[\d:]*\s*|^error: ", "", words)
                if words and not _MISSING.search(words):              # where the headers are is known to the build of the project, not here
                    found.append(Problem(int(m[1]), words[:240], True, command[0]))
        return once(found)


def _reader(name: str) -> str | None:
    if name == "bash" and os.name == "nt":
        from swarm.tools.local import _find_git_bash
        return _find_git_bash()
    return find(name)


def _call(args: list[str], text: str | None) -> subprocess.CompletedProcess | None:
    """Started outside of the project: a file like rust-toolchain.toml there could name another program."""
    from swarm.security.sandbox import scrub_env
    try:
        return subprocess.run(args, input=text, stdin=None if text is not None else subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=8, cwd=Path.home(), env=scrub_env(), **({"creationflags": 0x08000000} if os.name == "nt" else {}))
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


# ---------------------------------------------------------------------- /lsp ---


@dataclass(frozen=True)
class State:
    languages: str
    suffixes: tuple[str, ...]
    server: str                                             # the one in use, "" when there is none
    programs: str                                           # what does part of its work without it
    get: str                                                # how to have one


def state(only: str = "") -> list[State]:
    """Of every language, or only of the one with this file ending: looking for all programs takes a second."""
    out = []
    for group in GROUPS:
        if only and only not in group[0].kinds:
            continue
        suffixes = tuple(group[0].kinds)
        there = next((s for s in group if find(s.command[0])), None)
        programs = [c[0] for x in suffixes for c in _FORMATTERS.get(x, ()) if find(c[0])] + [c[0] for x in suffixes if (c := _READERS.get(x)) and _reader(c[0])]
        programs += ["swax"] if OURS & set(suffixes) else []
        first = next((s for s in group if s.get), group[0])
        out.append(State(", ".join(dict.fromkeys(group[0].kinds.values())), suffixes, there.name if there else "", ", ".join(dict.fromkeys(programs)),
                         f"/lsp install {first.name}" if first.get.startswith(("npm:", "pip:")) else first.get))
    return out


def to_get(suffix: str) -> str:
    """The server one could install for a file nothing here can lay out, or ""."""
    row = next((s for s in state(suffix) if suffix in s.suffixes), None)
    return row.get if row and not row.server and not row.programs and row.get.startswith("/lsp install") else ""


def suffixes_in(root: Path, most: int = 4000) -> set[str]:
    """The kinds of files a project has."""
    from swarm.tools.search import SKIP_DIRS
    out: set[str] = set()
    seen = 0
    for _, folders, files in os.walk(root):
        folders[:] = [f for f in folders if f not in SKIP_DIRS and not f.startswith(".")]
        out |= {Path(f).suffix.lower() for f in files}
        if (seen := seen + len(files)) > most:
            break
    return out


def meant(name: str) -> Server:
    """The server with this name, or for this language or file ending, in any case."""
    word = name.lower().lstrip(".")
    server = SERVERS.get(word) or next((s for s in SERVERS.values() if s.get and word and (word in s.kinds.values() or "." + word in s.kinds)), None)
    if server is None:
        raise ValueError(f"No language server named {name[:60]}. There are: {', '.join(SERVERS)}")
    return server


def install(name: str) -> str:
    """Puts a server into ~/.swax/servers, only when the user asks for it. Says what came of it."""
    server = meant(name)
    how, _, packages = server.get.partition(":")
    if how not in ("npm", "pip"):
        raise ValueError(f"swax can't install {server.name} by itself. This does it: {server.get}")
    folder = own_folder() / ("npm" if how == "npm" else "py")
    folder.mkdir(parents=True, exist_ok=True)
    if how == "npm":
        if not (npm := shutil.which("npm")):
            raise ValueError(f"{server.name} needs Node.js with npm, and this computer has none: https://nodejs.org")
        steps = [[npm, "install", "--prefix", str(folder), "--ignore-scripts", "--no-audit", "--no-fund", *packages.split()]]
    else:
        python = folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        steps = [[sys.executable, "-m", "venv", str(folder)]] if not python.is_file() else []
        steps += [[str(python), "-m", "pip", "install", "-q", "--disable-pip-version-check", *packages.split()]]
    from swarm.security.sandbox import scrub_env
    for step in steps:
        try:
            r = subprocess.run(step, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600, cwd=folder, env=scrub_env(), stdin=subprocess.DEVNULL,
                               **({"creationflags": 0x08000000} if os.name == "nt" else {}))
        except subprocess.TimeoutExpired:
            raise ValueError(f"{server.name}: the download took longer than 10 minutes and was stopped.") from None
        if r.returncode:
            raise ValueError(f"{server.name} could not be installed: {(r.stderr or r.stdout).strip()[-400:]}")
    if not find(server.command[0]):
        raise ValueError(f"{server.name} was installed, but its program {server.command[0]} is not there.")
    with _guard:
        _failed.clear()
    return server.name
