"""Reading a shell command the way the permission rules need it: which commands run in it, and whether one of them destroys something.

`git status && del a.py` is two commands, so a yes for `git status*` is no yes for it. This is no shell parser. When something can't be
told for sure, it counts as another command, and the user is asked.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from fnmatch import fnmatch
from pathlib import Path

_SPLIT = re.compile(r"&&|\|\||[;|&\n\r]")
_HARMLESS_REDIRECT = re.compile(r"\d?>&\d|&?\d?>>?\s*(?:/dev/null|\$null|nul(?![./\\:-]))\b", re.I)
_QUOTED = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")
_SHORTENS = re.compile(r"(?:(?:head|tail)(?:\s+-(?:\d+|[nc]\s*\d+))?|wc(?:\s+-[lwc])?)")       # of what comes through the pipe: no file is named
_CD = re.compile(r"cd\s+(?:/d\s+)?(\"[^\"]*\"|'[^']*'|\S+)")
_SECRET = re.compile(
    r"(?i)(?:\.env(?:\.[^\\/\s]+)?|\.envrc|id_(?:rsa|dsa|ecdsa|ed25519)|identity\.json|net-line\.json|auth\.json|trusted\.json|credentials(?:\.\w+)?|\.git-credentials|[._]netrc|\.npmrc|\.pypirc|\.pgpass|\.my\.cnf|"
    r"\.htpasswd|\.vault-token|token\.json|client_secret[^\\/]*\.json|service[-_]?account[^\\/]*\.json|secrets?\.(?:json|ya?ml|toml|env|txt)|"
    r".*\.(?:pem|key|p12|pfx|ppk|jks|keystore|kdbx))")
_SECRET_IN = re.compile(r"(?i)(?:^|/)(?:\.kube/config|\.docker/config\.json|\.aws/(?:config|credentials)|\.gnupg/.+|\.ssh/(?!known_hosts|.*\.pub$).+)$")


def clean_name(path: str) -> str:
    """As Windows opens it: `.env.`, `.env ` and `.env::$DATA` are all `.env`."""
    path = path.strip().strip("\"'").replace("\\", "/")
    return "/".join(p if p in (".", "..") else re.sub(r"(?<=.):(?::?\$\w+|:.*)$", "", p).rstrip(". ") or p for p in path.split("/"))


def is_secret(path: str) -> bool:
    """A file with keys or passwords in it, by its name."""
    path = clean_name(path)
    return _SECRET.fullmatch(path.rsplit("/", 1)[-1]) is not None or _SECRET_IN.search(path) is not None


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
    """No substitution, no writing into a file, nothing that starts another command inside."""
    blank = _HARMLESS_REDIRECT.sub(" ", _blank(command))
    return not re.search(r"\$\(|`|<\(|>\(|>|<<|[(){}]", blank)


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
_FETCH = r"\A(?>.*?\b(?:curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod)\b)"      # the first one is enough: from each of them, a long text took seconds
_WHOLE = [
    ("pipe remote script to shell", re.compile(rf"(?is){_FETCH}.*\|\s*(?:sudo\s+)?(?:[^\s|]*/)?(?:sh|bash|zsh|pwsh|powershell|python\d?|node|iex|invoke-expression)\b")),
    ("run text as a program", re.compile(r"(?i)\binvoke-expression\b|(?:^|[|;&]\s*)iex\s*[($\"']")),
    ("download a file and run it", re.compile(rf"(?is){_FETCH}(?>.*?(?:&&|;|\n)).*(?:\b(?:sh|bash|pwsh|powershell|python\d?|node|chmod\s+\+x|start)\s|(?:^|\s)\./|\.\\)")),
    ("delete files from a script", re.compile(r"(?i)shutil\.rmtree|os\.(?:remove|unlink|rmdir|removedirs)\b|\bfs\.(?:rm|unlink|rmdir)|\brimraf\b|\[io\.(?:file|directory)\]::delete")),
    ("disk / format / dd command", re.compile(r"(?i)\b(?:mkfs(?:\.\w+)?|diskpart|fdisk)\b|\bformat\s+[a-z]:|\bdd\s+(?:(?!\bdd\s).)*\bof=|\bcipher\s+/w|\bvssadmin\s+delete")),
    ("change the Windows registry", re.compile(r"(?i)\breg\s+(?:delete|add|import)\b")),
    ("system shutdown / reboot", re.compile(r"(?i)\b(?:shutdown|reboot|Stop-Computer|Restart-Computer)\b")),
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
