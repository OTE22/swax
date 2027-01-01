"""Reading a shell command the way the permission rules need it: which commands run in it, and whether one of them destroys something.

`git status && del a.py` is two commands, so a yes for `git status*` is no yes for it. This is no shell parser. When something can't be
told for sure, it counts as another command, and the user is asked.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Literal

_SPLIT = re.compile(r"&&|\|\||[;|&\n\r]")
_HARMLESS_REDIRECT = re.compile(
    r"(?:(?<![\w/\\.-])\d)?(?:>&\d|<&\d|>&-|<&-)|"
    r"(?:&|\*|\d)?(?:>>?\||>>?|<)\s*(?:/dev/null(?![./\\:-])|\$null(?![\w./\\:-])|nul(?![\w./\\:-]))",
    re.I,
)
_QUOTED = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")
_SHORTENS = re.compile(r"(?:(?:head|tail)(?:\s+-(?:\d+|[nc]\s*\d+))?|wc(?:\s+-[lwc])?)")       # of what comes through the pipe: no file is named
_CD = re.compile(r"cd\s+(?:/d\s+)?(\"[^\"]*\"|'[^']*'|\S+)")
_SECRET = re.compile(
    r"(?i)(?:\.env(?:\.[^\\/\s]+)?|\.envrc|id_(?:rsa|dsa|ecdsa|ed25519)|identity\.json|net-line\.json|auth\.json|trusted\.json|credentials(?:\.\w+)?|\.git-credentials|[._]netrc|\.npmrc|\.pypirc|\.pgpass|\.my\.cnf|"
    r"\.htpasswd|\.vault-token|token\.json|client_secret[^\\/]*\.json|service[-_]?account[^\\/]*\.json|secrets?\.(?:json|ya?ml|toml|env|txt)|"
    r".*\.(?:pem|key|p12|pfx|ppk|jks|keystore|kdbx))")
_SECRET_IN = re.compile(
    r"(?i)(?:^|/)(?:\.kube/config|\.docker/config\.json|\.aws/(?:config|credentials)|\.gnupg/.+|\.ssh/(?!known_hosts|.*\.pub$).+|"
    r"\.swax/(?:apps|permissions|guardrails|auth|trusted|identity|net-line|budget|spend_daily|gates)\.json|"
    r"\.swax/(?:apps_audit|guardrails_audit)\.jsonl(?:\.\d+)?)$"
)
_SWAX_SECURITY_FILES = frozenset({
    "apps.json", "permissions.json", "guardrails.json", "auth.json", "trusted.json",
    "budget.json", "spend_daily.json", "gates.json",
    "apps_audit.jsonl", "apps_audit.jsonl.1", "guardrails_audit.jsonl",
})
_PROTECTED_CONFIG_DIR = re.compile(r"(?i)(?:^|/)(?:\.agent|\.claude|\.git)(?:/|$)")
_REDIR_OP = re.compile(
    r"<<<|<<-?|<\(|>\(|"                                    # skipped: heredocs, herestrings, process substitutions
    r"(?P<rw><>)|"                                          # read+write redirection
    r"(?P<out>(?:&|\*|(?<![\w/\\.-])\d)?(?:>>|>\||>))|"     # output redirection (>, >>, >|, 2>, &>, *>)
    r"(?P<in>(?:(?<![\w/\\.-])\d)?<)"                       # input redirection (<, 0<)
)
_DYNAMIC_UNQUOTED = re.compile(r"[*?\[\]$`]")
_DYNAMIC_DQUOTED = re.compile(r"[$`]")


@dataclass(frozen=True)
class Redirection:
    direction: Literal["in", "out"]
    target: str
    dynamic: bool = False


def is_protected_config(path: str, root: Path) -> bool:
    """True when `path` targets sensitive repo/agent control files (.agent/, .claude/, .git/) inside `root`."""
    if not path:
        return False
    from swarm.workspace import Workspace

    cleaned = clean_name(path).removeprefix("./")
    candidates = [cleaned]
    try:
        full = Workspace(root=root).path(cleaned).resolve()
        candidates.append(full.relative_to(root.resolve()).as_posix())
    except (OSError, ValueError):
        pass
    return any(_PROTECTED_CONFIG_DIR.search(c) for c in candidates)


_HEREDOC_DELIM = re.compile(r"(?<!<)<<(-?)\s*(?:'([^'\r\n]+)'|\"([^\"\r\n]+)\"|\\?([A-Za-z_][\w.-]*))")


def _blank_heredoc_bodies(command: str, blank: str) -> str:
    """Replace heredoc body lines in `blank` with spaces so data lines like `a > b` aren't parsed as redirections."""
    if "<<" not in blank or "\n" not in blank:
        return blank
    cmd_lines = command.splitlines(keepends=True)
    blk_lines = blank.splitlines(keepends=True)
    out: list[str] = []
    pending: list[tuple[str, bool]] = []      # (delimiter, strip_tabs)
    for cline, bline in zip(cmd_lines, blk_lines, strict=False):
        if pending:
            delim, strip_tabs = pending[0]
            content = cline.rstrip("\r\n")
            if strip_tabs:
                content = content.lstrip("\t")
            out.append(" " * len(bline))
            if content == delim:
                pending.pop(0)
            continue
        out.append(bline)
        if "<<" in bline:
            for m in _HEREDOC_DELIM.finditer(cline):
                # Verify this `<<` was unquoted in `bline`
                if bline[m.start():m.start() + 2] != "<<":
                    continue
                if m.end() > m.start() + 2 and bline[m.start() + 2:m.start() + 3] == "<":
                    continue                  # herestring `<<<`
                delim = m.group(2) or m.group(3) or m.group(4) or ""
                if delim:
                    pending.append((delim, bool(m.group(1))))
    return "".join(out)


def redirections(command: str) -> list[Redirection]:
    """Extract file redirection targets (`>`, `>>`, `>|`, `2>`, `&>`, `*>`, `<`, `<>`) in linear time.

    Quoted operators (e.g. `echo "a > b"`), FD duplications (`2>&1`), null sinks (`/dev/null`, `$null`, `nul`),
    heredocs (`<<EOF` and their bodies), and process substitutions (`<(...)`) are excluded.
    Targets starting with `~` or containing unquoted globs/variables (`*`, `?`, `[`, `$`, `` ` ``) are marked `dynamic=True`.
    """
    if not command or (">" not in command and "<" not in command):
        return []
    blank = _blank_heredoc_bodies(command, _blank(command))
    blank = _HARMLESS_REDIRECT.sub(lambda m: " " * len(m[0]), blank)
    n = len(command)
    out: list[Redirection] = []
    for m in _REDIR_OP.finditer(blank):
        is_rw = m.group("rw") is not None
        is_out = m.group("out") is not None
        is_in = m.group("in") is not None
        if not (is_rw or is_out or is_in):
            continue
        pos = m.end()
        while pos < n and blank[pos] in " \t":
            pos += 1
        if pos >= n or blank[pos] in ";|&\n\r<>()":
            continue
        if blank[pos] == "&":                               # e.g. 2>&$fd or &> already handled
            continue
        # Scan target token using blank (where quoted interiors are '_') so quoted spaces stay intact
        start = pos
        while pos < n and blank[pos] not in " \t\r\n;|&<>()":
            pos += 1
        raw_token = command[start:pos]
        if not raw_token:
            continue
        quote = raw_token[0] if len(raw_token) >= 2 and raw_token[0] in ("'", '"') and raw_token[-1] == raw_token[0] else ""
        target = raw_token[1:-1] if quote else raw_token
        if not target:
            continue
        if quote == "'":
            dynamic = False
        elif quote == '"':
            dynamic = bool(_DYNAMIC_DQUOTED.search(target))
        else:
            dynamic = target.startswith("~") or bool(_DYNAMIC_UNQUOTED.search(target))
        if is_rw:
            out.append(Redirection("in", target, dynamic))
            out.append(Redirection("out", target, dynamic))
        elif is_out:
            out.append(Redirection("out", target, dynamic))
        else:
            out.append(Redirection("in", target, dynamic))
    return out


def clean_name(path: str) -> str:
    """As Windows opens it: `.env.`, `.env ` and `.env::$DATA` are all `.env`."""
    path = path.strip().strip("\"'").replace("\\", "/")
    return "/".join(p if p in (".", "..") else re.sub(r"(?<=.):(?::?\$\w+|:.*)$", "", p).rstrip(". ") or p for p in path.split("/"))


def is_secret(path: str) -> bool:
    """A file with keys or passwords in it, by its name."""
    path = clean_name(path)
    return _SECRET.fullmatch(path.rsplit("/", 1)[-1]) is not None or _SECRET_IN.search(path) is not None


def is_swax_security_config(path: str) -> bool:
    """True when `path` targets swax's own security control files (apps.json, permissions.json, guardrails.json, auth.json, trusted.json)."""
    if not path:
        return False
    cleaned = clean_name(path)
    low = cleaned.lower()
    if re.search(r"(?:^|/)\.swax/(?:(?:apps|permissions|guardrails|auth|trusted|budget|spend_daily|gates)\.json|(?:apps_audit|guardrails_audit)\.jsonl(?:\.\d+)?)$", low):
        return True
    try:
        from swarm import paths as _paths
        home = _paths.swax_home().resolve()
        candidate = Path(os.path.expanduser(cleaned)).resolve()
        return candidate.parent == home and candidate.name.lower() in _SWAX_SECURITY_FILES
    except (OSError, ValueError):
        return False


def targets_swax_security_config(command: str) -> bool:
    """True when a shell command references swax's own security policy files (preventing self-modification)."""
    if not command:
        return False
    for redir in redirections(command):
        if redir.direction == "out" and is_swax_security_config(redir.target):
            return True
    for raw_tok in re.findall(r"[^\s;|&<>\"']+", command):
        if is_swax_security_config(raw_tok):
            return True
    # by a detour: first into the folder, over a variable, or all files of the folder at once
    flat = command.replace("\\", "/")
    if re.search(r"(?i)\.swax/[^\s\"';|&]*[*?\[]", flat):
        return True
    return re.search(r"(?i)(?:\.swax(?:[/\s\"';&|)]|$)|swax_home)", flat) is not None and re.search(
        r"(?i)(?<![\w.-])(?:" + "|".join(re.escape(n) for n in sorted(_SWAX_SECURITY_FILES, key=len, reverse=True)) + r")(?![\w-])", flat) is not None


def _blank(command: str) -> str:
    """The command with the text in quotes blanked, so that signs in it don't count.
    Respects backslash-escaped quotes outside quotes; substitutions in double quotes still count."""
    out: list[str] = []
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if ch == "\\" and i + 1 < n:
            out.append(ch)
            out.append(command[i + 1])
            i += 2
            continue
        if ch == "'":
            end = command.find("'", i + 1)
            if end == -1:
                out.append(command[i:])
                break
            out.append("'" + "_" * (end - i - 1) + "'")
            i = end + 1
            continue
        if ch == '"':
            j = i + 1
            while j < n:
                if command[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if command[j] == '"':
                    break
                j += 1
            if j >= n:
                out.append(command[i:])
                break
            seg = command[i : j + 1]
            out.append(seg if ("$(" in seg or "`" in seg) else '"' + "_" * (len(seg) - 2) + '"')
            i = j + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def parts(command: str) -> list[str]:
    """The commands that it runs one after the other or through a pipe."""
    blank = _HARMLESS_REDIRECT.sub(lambda m: " " * len(m[0]), _blank(command))
    out, at = [], 0
    for m in _SPLIT.finditer(blank):
        out.append(command[at:m.start()])
        at = m.end()
    out.append(command[at:])
    return [p.strip() for p in out if p.strip()]


def plain(command: str) -> bool:
    """No substitution, no file redirection, nothing that starts another command inside."""
    blank = _HARMLESS_REDIRECT.sub(" ", _blank(command))
    return not re.search(r"\$\(|`|<\(|>\(|>|<|[(){}]", blank)


def everything(command: str) -> Iterator[str]:
    """Every command that may run in it, the ones in substitutions and quotes too, each in its simplest form. For rules that forbid."""
    yield command
    pieces = [command, *(m[0][1:-1] for m in _QUOTED.finditer(command))]
    for piece in pieces:
        for p in re.split(r"&&|\|\||[;|&\n\r`(){}]|\$\(", piece):
            p = " ".join(p.split())
            # Strip wrappers and their options (e.g. `sudo -u root rm -rf /`, `env -i rm -rf /`)
            while True:
                nxt = re.sub(
                    r"^(?:sudo(?:\s+(?:-[uUgCh]\s+\S+|-[A-Za-z]+))*|env(?:\s+(?:-[uSC]\s+\S+|-[A-Za-z]+|\w+=\S*))*|"
                    r"(?:command|exec|nohup|time|call|start|then|do|else)(?:\s+-[A-Za-z]+)*|\w+=\S*)\s+",
                    "",
                    p,
                )
                if nxt == p:
                    break
                p = nxt
            p = re.sub(r"^(git)(?:\s+(?:-C\s+\S+|-c\s+\S+|--git-dir\S*|--work-tree\S*|--no-pager|-P))+", r"\1", p)
            p = re.sub(r"(?i)^(\S+?)\.exe\b", r"\1", p)
            if p:
                yield p


def _fits(command: str, pattern: str) -> bool:
    """fnmatch, but `git status*` is not `git statusx`."""
    if not fnmatch(command, pattern):
        return False
    stem = pattern[:-1]
    if pattern.endswith("*") and stem and not re.search(r"[*?\[]", stem) and stem[-1].isalnum() and len(command) > len(stem):
        return not re.match(r"\w", command[len(stem):])
    return True


def doing(command: str, inside) -> list[str]:
    """Its commands without those that change nothing: `cd` into a folder of the project, and `| tail -20`."""
    return [p for p in parts(command) if not (_SHORTENS.fullmatch(p) or (m := _CD.fullmatch(p)) and inside(m[1].strip("\"'")))]


def allowed(command: str, patterns: list[str], inside) -> bool:
    """Whether rules for shell commands cover all of it. `inside(path)`: a folder of the project, so `cd` into it changes nothing."""
    command = command.strip()
    if any(p in ("*", command) for p in patterns):
        return True
    if not patterns or not plain(command):
        return False
    ran = doing(command, inside)
    return bool(ran) and all(any(_fits(p, pattern) for pattern in patterns) for p in ran)


def names_secret(command: str) -> str:
    """A file with secrets that is named in it, or ""."""
    for word in re.split(r"[\s=<>|;&()'\"`,]+", command):
        if len(word) > 3 and is_secret(word) and not re.search(r"(?i)\.(?:example|sample|template|dist)$", word):
            return word
    return ""


_DELETE = {"rm", "del", "erase", "rd", "rmdir", "ri", "remove-item"}
_DATABASE = re.compile(r"(?i)\.(?:db3?|sqlite[23]?|mdb|accdb|duckdb)$")
_THROWAWAY = re.compile(r"(?i)(?:^|[/\\_.-])(?:te?mp|tests?|scratch)(?:[/\\_.-]|\d|$)")
_FETCH = r"\A(?>.*?\b(?:curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod)\b)"      # the first one is enough: from each of them, a long text took seconds
_WHOLE = [
    ("pipe remote script to shell", re.compile(rf"(?is){_FETCH}.*\|\s*(?:sudo\s+)?(?:[^\s|]*/)?(?:sh|bash|zsh|pwsh|powershell|python\d?|node|iex|invoke-expression)\b")),
    ("run text as a program", re.compile(r"(?i)\binvoke-expression\b|(?:^|[|;&]\s*)iex\s*[($\"']")),
    ("download a file and run it", re.compile(rf"(?is){_FETCH}(?>.*?(?:&&|;|\n)).*(?:\b(?:sh|bash|pwsh|powershell|python\d?|node|chmod\s+\+x|start)\s|(?:^|\s)\./|\.\\)")),
    ("delete files from a script", re.compile(r"(?i)shutil\.rmtree|os\.(?:remove|unlink|rmdir|removedirs)\b|\bfs\.(?:rm|unlink|rmdir)|\brimraf\b|\[io\.(?:file|directory)\]::delete")),
    ("disk / format / dd command", re.compile(r"(?i)\b(?:mkfs(?:\.\w+)?|diskpart|fdisk)\b|\bformat\s+[a-z]:|\bdd\s+(?:(?!\bdd\s).)*\bof=|\bcipher\s+/w|\bvssadmin\s+delete")),
    ("change the Windows registry", re.compile(r"(?i)\breg\s+(?:delete|add|import)\b")),
    # `server.shutdown()` in a piece of code ends a server, not the computer
    ("system shutdown / reboot", re.compile(r"(?i)\b(?:shutdown|reboot|Stop-Computer|Restart-Computer)\b(?!(?<=\.shutdown)\s*\()")),
]


def destroys(command: str) -> str:
    """What makes this command risky, or ""."""
    for label, pattern in _WHOLE:
        if pattern.search(command):
            return label
    for p in everything(command):
        words = p.split()
        if not words:
            continue
        first, rest = words[0].strip("\"'").replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe"), [w.lower() for w in words[1:]]
        flags = [w for w in rest if w.startswith("-") or re.fullmatch(r"(?:/[a-z])+", w)]
        if first in _DELETE and any(w == "--recursive" or "/s" in (re.findall(r"/[a-z]", w) if w.startswith("/") else ()) or w.startswith("-rec") or re.fullmatch(r"-[a-z]*r[a-z]*", w) and len(w) < 6 for w in flags):
            return "recursive delete (rm -rf)" if first == "rm" else "recursive Windows delete (rmdir /s / del /s)" if first in ("rd", "rmdir", "del", "erase") else "PowerShell recursive force remove"
        if first in _DELETE and any(_DATABASE.search(w := x.strip("\"',")) and not _THROWAWAY.search(w) for x in rest):
            return "deletes a database, with everything that is stored in it"
        if first == "find" and ("-delete" in rest or re.search(r"-exec(?:dir)?\s+(?:rm|del|unlink)\b", p)):
            return "delete every file that is found"
        if first == "git" and rest:
            does = rest[0]
            if does == "reset" and "--hard" in rest or does == "clean" and any(re.fullmatch(r"-[a-z]*f[a-z]*|--force", w) for w in rest):
                return "git reset --hard / clean -fd"
            if does == "push" and any(w.startswith(("--force", "+")) or w in ("--mirror", "--delete", "-d") or re.fullmatch(r"-[a-z]*f[a-z]*", w) for w in rest[1:]):
                return "git force push"
            if does == "checkout" and ("--" in rest or "." in rest or "-f" in rest) or does == "restore" and "--staged" not in rest:
                return "throw away changes that are not committed"
            if does == "stash" and any(w in ("drop", "clear") for w in rest) or does == "branch" and "-D" in words:
                return "throw away work kept in git"
    return ""


_HISTORY = re.compile(r"(?i)(?:^|/)\.git(?:/|$)")
_HISTORY_IN_CODE = re.compile(r"(?i)[\"'/\\]\.git(?![\w.-])")
_HERE = re.compile(r"(?i)\$\{?PWD\}?|\$\(pwd\)|`pwd`")
_RUNS_ANOTHER = {"cmd", "powershell", "pwsh", "bash", "sh", "xargs", "find"}
_ONLY_SOME = ("-name", "-iname", "-path", "-ipath", "-wholename", "-regex", "-iregex")


def _really(path: str | Path, folders: dict[str, str] | None = None) -> str:
    """Where it is. A link at its end is not followed: deleting that deletes only the link."""
    folder, last = os.path.split(os.path.abspath(path))
    folders = {} if folders is None else folders            # a command may name thousands of files of one folder
    if folder not in folders:
        folders[folder] = os.path.realpath(folder)
    return os.path.normcase(os.path.join(folders[folder], last))


def in_history(path: str, root: Path) -> bool:
    """Whether this file or folder of the project is a .git, or in one."""
    names = [clean_name(path)]
    try:
        names.append((Path(root) / names[0]).resolve().relative_to(Path(root).resolve()).as_posix())        # app/../.git, GIT~1
    except (OSError, ValueError):
        pass
    return not names[0].endswith(".lock") and any(_HISTORY.search(os.path.normpath(n).replace("\\", "/")) for n in names)


def loses_history(command: str, root: Path) -> str:
    """Whether it deletes a .git, or a folder with the .git of the project in it: what nobody can bring back. "" if not."""
    why = "deletes the git history (.git): all commits and branches that are nowhere else"
    script = next(pattern for label, pattern in _WHOLE if label == "delete files from a script")
    if script.search(command) and _HISTORY_IN_CODE.search(command):
        return why
    folders: dict[str, str] = {}
    top = _really(root)
    kept = next((d for d in (Path(top), *Path(top).parents) if (d / ".git").exists()), None)      # the folder with the history, if there is one
    kept = os.path.normcase(kept) if kept else ""

    def is_history(word: str, forced: bool) -> bool:
        name = clean_name(_HERE.sub(".", word))
        if not name or name.startswith("-") or name.endswith(".lock"):
            return False
        if os.name == "nt" and re.match(r"/[a-zA-Z]/", name):        # Git Bash. `/s` alone is an option of rmdir
            name = f"{name[1]}:{name[2:]}"
        full = os.path.isabs(name)
        at = _really(os.path.join(root, os.path.expanduser(name)), folders)
        if kept and (kept == at or kept.startswith(at.rstrip("\\/") + os.sep)):
            return True                 # first of all: the project itself may be in a temporary folder
        if full and kept and at.startswith(kept.rstrip("\\/") + os.sep):
            name = os.path.relpath(at, kept).replace("\\", "/")
        elif name.startswith("/tmp/"):
            return False
        if _THROWAWAY.search(name) and not os.path.isabs(name):
            return False
        last = name.rstrip("/").rsplit("/", 1)[-1]
        if _HISTORY.search(name) or last.startswith(".") and re.search(r"[*?\[]", last) and fnmatch(".git", last):
            return True
        return bool(kept) and forced and name in ("*", "./*") and kept == top

    found = [w for w in re.split(r"[\s|]+", command) if _HISTORY.search(clean_name(w).replace("\\", "/"))] if "xargs" in command else []
    for p in everything(command):
        words = p.split()
        names = [w.strip("\"'").replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe") for w in words]
        if not names:
            continue
        low = [w.lower() for w in words]
        if names[0] == "find" and "-delete" in low and not any(w in _ONLY_SOME for w in low) and is_history(words[1], False):
            return why
        at = 0 if names[0] in _DELETE else next((n for n, w in enumerate(names) if w in _DELETE), -1) if names[0] in _RUNS_ANOTHER else -1
        if at < 0:
            continue
        forced = any(re.fullmatch(r"-fo(?:rce)?", w) for w in low)
        if any(is_history(w, forced) for w in words[at + 1:]) or names[0] == "xargs" and found or names[0] == "find" and any(_HISTORY.search(clean_name(w)) for w in words):
            return why
    return ""


def names_of(path: str, root: Path) -> list[str]:
    """How a rule may call this file: as it is written, from the project's folder, and in full."""
    from swarm.workspace import Workspace
    names = [path, clean_name(path).removeprefix("./")]
    try:
        full = Workspace(root=root).path(clean_name(path)).resolve()
        names.append(full.as_posix())
        names.append(str(full))
        names.append(full.relative_to(root.resolve()).as_posix())
    except (OSError, ValueError):
        pass
    return names
