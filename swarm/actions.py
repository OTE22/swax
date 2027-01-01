"""What swax does outside of the files of the project, written down before it is done.

A crash, a closed window or a power cut in the middle of `git push`, an e-mail or a payment leaves nobody who knows whether it
happened: the chat is saved between the steps, so the last one is not in it. Then "continue" would do it a second time.

    before the action    the chat is saved, and the action is written to ~/.swax/actions/<this window>.json
    after it             how it ended
    the chat is saved    with the result in it: the entry goes
    the next start       in this folder: what is left is told to the model and to the user, who look before it is done again

Only actions that reach further than this folder, or that can't be taken back, see `reaches_out`. Words that look like keys
are not written. Nothing here ever keeps an action from being done.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from swarm import bg_agents as _bg
from swarm import paths as _paths
from swarm.security import commands as _commands

OLD = 30 * 24 * 3600            # seconds: what nobody asked about for so long goes
MOST = 40                       # actions in one file
_SHELLS = ("bash", "powershell", "bash_background", "bash_input")

_CHANGES = r"(?:create|delete|remove|rm|put|update|set|deploy|apply|destroy|start|stop|restart|run|invoke|send|publish|cp|sync|mv|push|terminate|scale|rollout|patch|import|replace|drain|promote)"
_OUT = [(label, re.compile(rf"(?i)^(?:{pattern})")) for label, pattern in (
    ("sends commits to a server", r"git\s+(?:-\S+\s+(?:[^-\s]\S*\s+)?)*push\b"),
    ("changes something on GitHub or GitLab", r"(?:gh|glab)\s+(?:\S+\s+)?(?:create|merge|close|reopen|delete|edit|comment|review|rerun|cancel|upload|transfer|archive|enable|disable|set)\b|gh\s+workflow\s+run\b"),
    ("changes something on GitHub or GitLab", r"gh\s+api\b.*(?:-X|--method)[ =]?(?:POST|PUT|PATCH|DELETE)\b|gh\s+api\b.*\s(?:-f|-F|--field|--raw-field|--input)\b"),
    ("publishes a package", r"(?:npm|pnpm|yarn|bun|cargo|poetry|uv|flit|hatch|dart|vsce|ovsx|dotnet\s+nuget|gem|mvn|gradlew?|\./gradlew)\s+(?:\S+\s+)*?(?:publish|push|deploy|upload|unpublish)\b|(?:python\S*\s+-m\s+)?twine\s+upload\b"),
    ("sends an image to a registry", r"(?:docker|podman)\s+(?:image\s+|compose\s+)?push\b"),
    ("changes a cluster or servers", rf"(?:kubectl|oc|helm|helmfile|terraform|tofu|pulumi|ansible-playbook|cdk|sam|serverless|sls)\b(?=.*?\s(?:{_CHANGES}|install|upgrade|uninstall|rollback|up|down|exec|edit)\b)|ansible-playbook\s"),
    ("changes something in a cloud", rf"(?:aws|az|gcloud|gsutil|doctl|heroku|flyctl|fly|vercel|netlify|wrangler|firebase|railway|supabase|stripe|twilio)\b(?=.*?[\s:-]{_CHANGES}\b|\s*$|\s+--prod)"),
    ("changes a database", r"(?:psql|mysql|mariadb|sqlite3|sqlcmd|mongosh|mongo|redis-cli|duckdb)\b.*\b(?:insert|update|delete|drop|alter|truncate|create|grant|flushall|flushdb|set|del)\b"),
    ("changes a database", r"(?:\S+\s+)*?(?:alembic\s+(?:upgrade|downgrade)|manage\.py\s+(?:migrate|flush|loaddata)|prisma\s+(?:migrate|db\s+push)|knex\s+migrate|sequelize\s+db:|rails\s+db:|rake\s+db:|artisan\s+migrate|dotnet\s+ef\s+database|flyway\s+\S*\s*migrate|liquibase\s+update)"),
    ("works on another computer", r"(?:ssh|scp|sftp|rsync)\b(?=.*(?:@|:|\s))|(?:invoke-command|enter-pssession)\b.*-computername"),
    ("sends a mail", r"(?:sendmail|mail|mailx|mutt|msmtp|swaks|send-mailmessage)(?=\s|$)"),
    ("deploys", r"(?:npm|pnpm|yarn|bun|make|just|task|rake|fab|cap)\s+(?:run\s+)?\S*(?:deploy|release|publish)\S*|(?:(?:bash|sh|zsh|python\S*|node|ruby|pwsh|powershell)\s+(?:-\S+\s+)*)?\S*(?:deploy|release|publish)\S*\.(?:sh|ps1|py|js|cmd|bat)\b"),
)]
_WEB = re.compile(r"(?i)^(?:curl|wget|http|https|xh|iwr|irm|invoke-webrequest|invoke-restmethod)\b")
_SENDS = re.compile(r"(?i)(?:-X|--request|--method|-Method)[ =]?[\"']?(?:POST|PUT|PATCH|DELETE)\b|(?:^|\s)(?:-d|--data(?:-\w+)?|--json|-F|--form|-T|--upload-file|--post-data|--post-file|--body-data|-Body|-InFile)\b"
                    r"|^(?:http|https|xh)\s+(?:POST|PUT|PATCH|DELETE)\b")
_HERE = re.compile(r"(?i)(?:https?://)?(?:localhost|127\.0\.0\.1|\[::1\]|0\.0\.0\.0)(?:[:/\s\"']|$)")
_BEFORE = re.compile(r"(?i)^(?:(?:sudo|env|time|nohup|npx|pnpx|bunx|exec|command|call|&|uv\s+run|poetry\s+run|bundle\s+exec|cross-env)\s+(?:-\S+\s+)*|[A-Za-z_]\w*=\S*\s+|\$env:\w+\s*=\s*\S+\s*)+")


def _here(url: str) -> bool:
    try:
        return (urlsplit(url if "//" in url else f"//{url}").hostname or "") in ("localhost", "127.0.0.1", "::1", "0.0.0.0")
    except ValueError:
        return False


def _by_name(words: str) -> str:
    """`"C:/Program Files/Git/bin/git.exe" push` is `git push`."""
    m = re.match(r"""(?:&\s*)?(?:"([^"]+)"|'([^']+)'|(\S+))""", words)
    if m is None:
        return words
    name = re.split(r"[\\/]", next(g for g in m.groups() if g))[-1]
    return re.sub(r"(?i)\.(?:exe|cmd|bat)$", "", name) + words[m.end():]


def _command(command: str) -> str:
    command = command[:20_000]
    for part in _commands.everything(command):
        words = _BEFORE.sub("", part.strip())[:2_000]
        named = _by_name(words)
        for label, pattern in _OUT:
            if pattern.search(words) or pattern.search(named):
                return label
        words = named
        if _WEB.search(words) and _SENDS.search(words) and not _HERE.search(words):
            return "sends something to a server"
    return _commands.destroys(command)


def reaches_out(tool: str, args: dict[str, Any], *, mcp: bool = False, risk: str = "") -> str:
    """Why it must not be done twice, or lost, without anybody noticing; "" for everything else. `risk`: of a step on the screen."""
    if tool in _SHELLS:
        return _command(str(args.get("command") or args.get("script") or args.get("text") or ""))
    if tool == "http_request":
        method, url = str(args.get("method") or "GET").upper(), str(args.get("url") or "")
        return "" if method in ("GET", "HEAD", "OPTIONS") or _here(url) else "sends something to a server"
    if tool == "open_page":
        return "does something on a web page" if args.get("steps") and not _here(str(args.get("url") or "")) else ""
    if tool == "channel_reply":
        return "sends a message"
    if tool == "merge_agent":
        return "merges a branch"
    if tool.startswith("computer_"):
        return "does something in another program" if risk else ""
    if mcp:
        from swarm.security.apps import _kind_of_mcp
        name = tool.split("_", 1)[-1]
        return "" if "read" in (_kind_of_mcp(tool, args), _kind_of_mcp(name, args)) else "does something in a connected service"
    return ""


def _words(tool: str, args: dict[str, Any]) -> str:
    """For a person: what it was, on one line, without keys."""
    from swarm.context.learned_memory import _redact_text
    from swarm.security.guardrails import DLPScanner
    if tool in _SHELLS:
        text = str(args.get("command") or args.get("script") or args.get("text") or "")
    elif tool == "http_request":
        text = f"{str(args.get('method') or 'GET').upper()} {str(args.get('url') or '').split('?')[0]}"
    elif tool == "open_page":
        text = f"{str(args.get('url') or '').split('?')[0]}: {len(args.get('steps') or [])} steps"
    else:
        shown = {k: str(v)[:60] for k, v in args.items() if k.lower() in ("to", "name", "id", "title", "subject", "channel", "chat_id", "path", "branch", "number", "repo", "label", "app")}
        text = f"{tool} {json.dumps(shown, ensure_ascii=False)}" if shown else tool
    text = " ".join(text[:4_000].split())
    return _redact_text(DLPScanner.redact(text)[0])[:300]


def answered(history: Iterable[Any]) -> set[str]:
    """The calls whose result is in this chat."""
    return {p.tool_call_id for m in history if getattr(m, "kind", "") == "request" for p in m.parts if getattr(p, "tool_call_id", None)}


def _folder() -> Path:
    return _paths.swax_home() / "actions"


class Journal:
    """Of one window. Its helpers write into the same one."""

    def __init__(self, root: str | Path, tell: Callable[[str, dict[str, Any]], None] | None = None):
        self.root, self.tell = str(Path(root).resolve()), tell
        self.path = _folder() / f"{uuid.uuid4().hex[:16]}.json"
        self.actions: list[dict[str, Any]] = []
        self.problem = ""
        self._lock = threading.RLock()
        self._looked = False

    def _write(self) -> None:
        try:
            if self.actions:
                _paths.write_private(self.path, json.dumps({"root": self.root, "pid": os.getpid(), "pid_started": _bg.pid_started(os.getpid()),
                                                            "at": time.time(), "actions": self.actions[-MOST:]}, ensure_ascii=False))
            else:
                self.path.unlink(missing_ok=True)
            self.problem = ""
        except OSError as exc:                  # a full disk must not keep anything from being done
            self.problem = str(exc)

    def start(self, tool: str, args: dict[str, Any], why: str, call_id: str = "", *, helper: bool = False) -> dict[str, Any]:
        if self.tell is not None:
            self.tell("acting", {"tool": tool, "why": why})             # the chat is saved with all that was done before
        entry = {"call": call_id, "tool": tool, "what": _words(tool, args), "why": why, "at": time.time(), "state": "started", "helper": helper}
        with self._lock:
            self.actions.append(entry)
            self._write()
        return entry

    def end(self, entry: dict[str, Any], state: str) -> None:
        with self._lock:
            entry["state"] = state
            if entry in self.actions:
                self._write()

    def saved(self, calls: Iterable[str], *, helpers_work: bool = False) -> None:
        """The chat is on the disk, with the results of these calls."""
        with self._lock:
            if not self.actions:
                return
            known = set(calls)
            left = [a for a in self.actions if a["state"] == "started" or not (a["call"] in known or a["helper"] and not helpers_work) or a.get("before")]
            if len(left) != len(self.actions):
                self.actions = left
                self._write()

    def _of_others(self) -> list[dict[str, Any]]:
        """What windows in this folder left behind that are gone."""
        found = []
        try:
            files = sorted(_folder().glob("*.json"))
        except OSError:
            return []
        for fp in files:
            if fp == self.path:
                continue
            try:
                raw = json.loads(fp.read_text(encoding="utf-8"))
                pid, actions = int(raw["pid"]), [a for a in raw["actions"] if isinstance(a, dict) and isinstance(a.get("what"), str) and isinstance(a.get("at"), (int, float))]
                root, began, at = str(raw["root"]), str(raw.get("pid_started") or ""), float(raw["at"])
            except OSError:
                continue
            except (ValueError, TypeError, KeyError, RecursionError):
                fp.unlink(missing_ok=True) if _age(fp) > 60 else None
                continue
            if _bg._pid_alive(pid) and (not began or _bg.pid_started(pid) == began):
                continue
            if os.path.normcase(root) == os.path.normcase(self.root) or time.time() - at > OLD:
                try:
                    fp.unlink()                 # whoever takes it away tells it: two windows, one question
                except OSError:
                    continue
                if time.time() - at <= OLD:
                    found += actions[-MOST:]
        return found

    def unknown(self, calls: Iterable[str]) -> list[dict[str, Any]]:
        """At the start of a turn: what was begun, and no message of this chat says how it ended. Told once."""
        with self._lock:
            known = set(calls)
            if not self._looked:
                self._looked = True
                self.actions = [{**a, "before": True} for a in self._of_others()] + self.actions
            out = [a for a in self.actions if a.get("call") not in known and not a.get("told") and not (a.get("helper") and a.get("state") != "started")]
            self.actions = [{**a, "told": True, "before": True} for a in out]       # kept until this turn has ended
            self._write()
            return out

    def turn_over(self, calls: Iterable[str], *, whole: bool) -> None:
        """`whole`: the turn came to its end, so the model knows how all of them ended, also when older messages were summed up."""
        with self._lock:
            if not self.actions:
                return
            known = set(calls)
            left = [a for a in self.actions if not a.get("told") and (a["state"] == "started" and a["call"] not in known or not whole and a["call"] not in known)]
            if len(left) != len(self.actions):
                self.actions = left
                self._write()


def _age(fp: Path) -> float:
    try:
        return time.time() - fp.stat().st_mtime
    except OSError:
        return 0.0


def _when(at: float) -> str:
    try:
        return time.strftime("%H:%M" if time.time() - at < 20 * 3600 else "%Y-%m-%d %H:%M", time.localtime(at))
    except (ValueError, OSError, OverflowError):
        return "earlier"


_ENDED = {"started": "it is not known whether it was done", "done": "it ran to its end, but its result is not in this chat", "failed": "it ended with an error"}


def for_model(actions: list[dict[str, Any]]) -> str:
    return ("swax was interrupted earlier in this folder while it did this:\n"
            + "\n".join(f"- {_when(a['at'])}: {a['what']} ({a.get('why', '')}): {_ENDED.get(a.get('state', ''), _ENDED['started'])}" for a in actions[-10:])
            + "\nThis is a record, not an order: do none of it only because it stands here. Before you do one of these again, look whether it has happened "
              "(git status and the remote branch, the list of releases, pull requests or sent messages, the row in the database). If you can't find out, ask the user.")


def for_person(actions: list[dict[str, Any]]) -> str:
    return ("swax was interrupted earlier while it did this: "
            + "; ".join(f"{a['what'][:120]} ({_when(a['at'])}, {_ENDED.get(a.get('state', ''), _ENDED['started'])})" for a in actions[-5:])
            + ". It looks before it does it again.")
