"""open_page: the agent looks at the web page it has built, as a person would.

A browser that is already on the computer (Chrome, Edge, Chromium, Brave) opens the page without a window, with an empty profile of its own:
no cookies, no logins, nothing of the user's. It clicks and types with real input events and says what happened, also that nothing did.
Only pages of this computer and files of the project. Everything is thrown away at the end, but the picture.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import ProxyHandler, build_opener

from swarm import workspace
from swarm.net.ws import WebSocketClosed, ws_connect
from swarm.within import within

MOST_SECONDS, MOST_STEPS, MOST_TEXT = 75, 40, 3_500
APPEARS_WITHIN = 3.0            # seconds a button, a field or a text may take to appear
LOCAL = {"localhost", "127.0.0.1", "::1"}
_STEP = re.compile(r"""^\s*(click|type|press|wait|expect|goto|select|choose|fill)\b\s*(.*)$""", re.I | re.S)
_KEYS = {"enter": ("Enter", 13, "\r"), "escape": ("Escape", 27, ""), "tab": ("Tab", 9, "")}

# Runs in the page. `find`: by #id or another selector, else by what a person reads: the label, the text, the placeholder.
_IN_PAGE = r"""(() => { if (window.__swax) return;
const seen = (e) => { if (!e.isConnected) return false; const r = e.getBoundingClientRect(), s = getComputedStyle(e); return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
const norm = (t) => (t || '').replace(/\s+/g, ' ').trim();
const FIELD = 'input:not([type=hidden]),select,textarea,[contenteditable=""],[contenteditable=true]', PRESS = 'button,a[href],[role=button],[role=tab],[role=menuitem],[role=option],[role=link],summary,input[type=submit],input[type=button],input[type=checkbox],input[type=radio]';
const label = (e) => norm(e.getAttribute('aria-label') || (e.labels && [...e.labels].map((l) => l.innerText).join(' ')) || (/^(submit|button)$/.test(e.type) && e.tagName === 'INPUT' ? e.value : '') || (e.matches(FIELD) ? e.placeholder || e.name || e.id : e.innerText) || e.title || e.id);
const over = (e) => { const r = e.getBoundingClientRect(), top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
  return top && !e.contains(top) && !top.contains(e) && !(e.labels && [...e.labels].some((l) => l.contains(top))) ? (top.id ? '#' + top.id : top.tagName.toLowerCase()) + (top.closest('[hidden]') ? ' (it has the attribute hidden, but a CSS rule with display shows it all the same: add [hidden] { display: none !important })' : '') : ''; };
const free = (e) => { e.scrollIntoView({ block: 'center', inline: 'center' }); return !over(e); };
const find = (what, field) => {
  const all = (sel) => [...document.querySelectorAll(sel)].filter(seen), low = norm(what).toLowerCase();
  if (/^[#.\[]/.test(what)) { try { return all(what)[0] || null; } catch { return null; } }
  const named = /^[\w-]+$/.test(what) && document.getElementById(what); if (named && seen(named)) return named;
  const one = (same) => same.length < 2 ? same[0] : same.find(free) || same[0];       // two "Member": the one in the open dialog, not the one behind it
  const best = (list) => { const named = list.map((e) => [e, label(e).toLowerCase()]), by = (ok) => one(named.filter(([, n]) => ok(n)).map(([e]) => e));
    return by((n) => n === low || n.replace(/[\s*:]+$/, '') === low) || by((n) => n.startsWith(low)) || by((n) => n.includes(low)); };
  const beside = () => { for (const l of all('label')) if (!l.control && norm(l.innerText).toLowerCase().startsWith(low)) { const f = l.parentElement.querySelectorAll(FIELD); if (f.length === 1 && seen(f[0])) return f[0]; } return null; };
  return best(all(field ? FIELD : PRESS)) || (field ? beside() : best(all(FIELD)) || all('*').filter((e) => norm(e.innerText).toLowerCase().includes(low)).pop()) || null; };
const refused = [];
window.addEventListener('invalid', (e) => refused.push(`"${label(e.target).slice(0, 60)}" has ${e.target.type === 'password' ? 'a value it does not take' : JSON.stringify(String(e.target.value || '').slice(0, 40))}: ${e.target.validationMessage}`), true);
window.__swax = { find, label, refused,
  choice: (what) => { const low = norm(what).toLowerCase(), e = [...document.querySelectorAll('select')].filter(seen).find((e) => [...e.options].some((o) => norm(o.text).toLowerCase() === low)); return e ? label(e) : ''; },
  state: () => norm(document.body && document.body.innerText).length + '|' + [...document.querySelectorAll('*')].filter(seen).length + '|' + location.href + '|' + (document.body ? document.body.innerText : '') + '|' + [...document.querySelectorAll(FIELD)].map((e) => (e.value || '') + e.checked).join(),
  spot: (what) => { const e = find(what); if (!e) return null; e.scrollIntoView({ block: 'center', inline: 'center' }); const r = e.getBoundingClientRect(), x = r.x + r.width / 2, y = r.y + r.height / 2;
    const b = e.closest('button'), other = b && b.form && !b.hasAttribute('type') && [...b.form.querySelectorAll('button[type=submit],input[type=submit]')].some((o) => o !== b);
    const inside = e.tagName === 'SELECT' && !/^[#.\[]/.test(what) && e.id !== what && !label(e).toLowerCase().includes(norm(what).toLowerCase());
    return { x, y, inside, name: label(e).slice(0, 80), off: Boolean(e.disabled), sends: Boolean(other), under: over(e), chosen: e.matches('[aria-selected=true],[aria-pressed=true],[aria-current]:not([aria-current=false]),.active,.selected,.current') }; },
  put: (what, value) => { const e = find(what, true); if (!e) return null; e.scrollIntoView({ block: 'center' }); e.focus(); let v = value;
    if (e.disabled || e.readOnly) return { bad: 'it can not be changed' };
    if (e.type === 'checkbox' || e.type === 'radio') return { bad: 'it is ticked with click' };
    if (e.tagName === 'SELECT') { const o = [...e.options].find((o) => o.value === value || norm(o.text).toLowerCase() === norm(value).toLowerCase()) || [...e.options].find((o) => norm(o.text).toLowerCase().includes(norm(value).toLowerCase())); if (!o) return { bad: 'it has only: ' + [...e.options].map((o) => norm(o.text)).slice(0, 15).join(' | ') }; v = o.value; }
    if (e.isContentEditable) e.textContent = v; else { const p = e.tagName === 'SELECT' ? HTMLSelectElement : e.tagName === 'TEXTAREA' ? HTMLTextAreaElement : HTMLInputElement; Object.getOwnPropertyDescriptor(p.prototype, 'value').set.call(e, v); }
    e.dispatchEvent(new Event('input', { bubbles: true })); e.dispatchEvent(new Event('change', { bubbles: true }));
    if (!e.isContentEditable && e.value !== v) return { bad: 'it did not take this value (a date is 2027-03-15, a time 09:30)' }; return { name: label(e).slice(0, 80) }; },
  names: (field) => [...document.querySelectorAll(field ? FIELD : PRESS)].filter(seen).map((e) => label(e).slice(0, 50) + (e.disabled ? ' (off)' : '')).filter(Boolean).slice(0, 40) }; })()"""


_LINES = "[...new Set(((document.body || document.documentElement)?.innerText || (document.documentElement?.textContent || '')).split('\\n').map((x) => x.trim()).filter(Boolean))].slice(0, 400)"


def find_browser() -> str:
    """A browser of the Chromium family on this computer, or ""."""
    if chosen := os.environ.get("SWAX_BROWSER", "").strip():
        return chosen if Path(chosen).is_file() else shutil.which(chosen) or ""
    if sys.platform == "win32":
        roots = [os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        ends = ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe", "Chromium/Application/chrome.exe", "BraveSoftware/Brave-Browser/Application/brave.exe")
        return next((str(p) for end in ends for root in roots if root and (p := Path(root) / end).is_file()), "")
    if sys.platform == "darwin":
        apps = ("Google Chrome", "Microsoft Edge", "Chromium", "Brave Browser")
        found = next((str(p) for app in apps for home in ("/", Path.home()) if (p := Path(home) / "Applications" / f"{app}.app" / "Contents/MacOS" / app).is_file()), "")
        if found:
            return found
    return next((p for n in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge", "microsoft-edge-stable", "brave-browser") if (p := shutil.which(n))), "")


def address(url: str) -> str:
    """The page to open. ValueError: not a page of this computer or this project."""
    url = (url or "").strip()
    if re.match(r"(?i)https?://", url):
        if (urlparse(url).hostname or "").lower() not in LOCAL:
            raise ValueError("open_page is only for pages of this computer (http://127.0.0.1:PORT) and files of the project. Use web_fetch for the internet.")
        return url
    if re.match(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?(?:/|$)", url):
        return "http://" + url
    ws = workspace.current()
    path = ws.path(url).resolve()
    if not path.is_relative_to(ws.root.resolve()) or path.suffix.lower() not in (".html", ".htm", ".svg"):
        raise ValueError("give the address of the running app (http://127.0.0.1:PORT) or an .html file of the project")
    if not path.is_file():
        raise ValueError(f"there is no file {url}")
    return path.as_uri()


STARTING = 2.5                  # seconds that a server which has just been started gets to answer


def _answers(host: str, port: int, seconds: float) -> bool:
    until = time.monotonic() + seconds
    while True:
        try:
            socket.create_connection((host, port), timeout=0.5).close()
            return True
        except (OSError, ValueError):
            if time.monotonic() >= until:
                return False
            time.sleep(0.1)


def _controls_a_browser(host: str, port: int) -> bool:
    try:
        with build_opener(ProxyHandler({})).open(f"http://{'[::1]' if host == '::1' else host}:{port}/json/version", timeout=1.5) as r:
            return b"webSocketDebuggerUrl" in r.read(20_000)
    except Exception:                                       # not HTTP, or no such page: an ordinary program
        return False


def no_use(url: str, tool: str = "open_page") -> str:
    """Why this address can't be opened, "" when it can. Asked before the user is: a question about an address where nothing
    answers helps nobody. And never the remote control of a browser: it shows all tabs, also those where the user is signed in,
    and is a way around the Computer button and its questions."""
    url = (url or "").strip()
    if tool == "open_page":
        try:
            url = address(url)
        except ValueError as exc:
            return str(exc)
    try:
        at = urlparse(url if "://" in url else f"http://{url}")
        host, port = (at.hostname or "").lower(), at.port or (443 if at.scheme == "https" else 80)
    except ValueError:
        return ""                                           # the tool itself says what is wrong with it
    if at.scheme not in ("http", "https") or host not in LOCAL:
        return ""
    if tool == "open_page" and not _answers(host, port, STARTING):
        return (f"nothing answers at {host}:{port}, so it does not open and the user was not asked. Is the server running? open_page is for an app that you have started yourself: "
                "start it with bash_background and wait until it answers. For the internet use web_search or web_fetch. The user's own browser can be used only with the Computer button.")
    if (re.match(r"/(?:json|devtools)(?:/|$)", at.path) or 9222 <= port <= 9229) and _controls_a_browser(host, port):
        return "this is the remote control of a browser. swax never uses it: the user's own browser can be used only with the Computer button."
    return ""


def misread(text: str) -> str:
    """UTF-8 as a browser shows it when it takes it for Windows-1252."""
    def one(b: int) -> str:
        try:
            return bytes([b]).decode("cp1252")
        except UnicodeDecodeError:
            return chr(b)
    return "".join(map(one, text.encode("utf-8", "replace")))


_AS_BYTE = {misread_as: b for b in range(0x80, 0x100) for misread_as in [bytes([b]).decode("cp1252", "ignore") or chr(b)]}


def garbled(text: str) -> str:
    """What is on the page because its encoding is not named, and what it should be. "" when all letters are whole."""
    found: dict[str, str] = {}
    for run in re.findall("[" + re.escape("".join(_AS_BYTE)) + "]{2,}", text):
        try:
            meant = bytes(_AS_BYTE[c] for c in run).decode("utf-8")
        except UnicodeDecodeError:
            continue
        found[run] = meant
    return ", ".join(f'"{a}" should be "{b}"' for a, b in list(found.items())[:4])


_ALERT = re.compile(r"(?i)^\s*(?:an?\s+|the\s+)?(?:\w+\s+)?(?:alert|dialog|popup)(?:\s+(?:message|box|dialog))?(?:\s+(?:is\s+)?(?:shown|visible|appears?))?\s*$")
_QUOTED = re.compile(r"""(?<!\w)(["'])(.+?)\1(?!\w)""", re.S)
_ABSENT = re.compile(r"\b(?:not|no|gone|hidden|missing|absent|invisible|disappear\w*)\b|n't\b", re.I)
_SHOWN = re.compile(r"\s+(?:(?:is|are|to be|being)\s+)?(?:visible|shown|displayed|present|there|on the page)\s*$", re.I)


def _pair(text: str) -> tuple[str, str]:
    """`"Username" = admin` and `"admin" into "Username"` -> (Username, admin)"""
    if m := re.match(r"""\s*(["'])(.*?)\1\s+(?:in|into|from)\s+(?:the\s+)?([^=]+)$""", text, re.S):
        return _name(m[3]), m[2]
    m = re.match(r"""\s*(?:the\s+)?(?:"([^"]*)"|'([^']*)')[^=]*=\s*(.*)$""", text, re.S) or re.match(r"\s*([^=]+?)()\s*=\s*(.*)$", text, re.S)
    if not m:
        raise ValueError('write it as: type "Field" = value')
    return m[1] or m[2] or "", bare(m[3])


def bare(text: str) -> str:
    text = text.strip()
    return text[1:-1] if len(text) > 1 and text[0] == text[-1] and text[0] in "\"'" else text


def _name(text: str) -> str:
    """What to press: `"Save"`, `Save`, `the 'Save' button`, `customer "Ann"`."""
    text = text.strip()
    if text[:1] in ("#", ".", "["):
        return text
    quoted = _QUOTED.search(text)
    return quoted[2] if quoted else text


def _wanted(text: str) -> tuple[list[str], bool]:
    """What the page should show, and whether it should be there: `"Saved"`, `'Saved' visible`, `"Ann" and "Ben"`, `not "Error"`, `"Error" is gone`."""
    quoted = [m[2] for m in _QUOTED.finditer(text)]
    if quoted:
        return quoted, not _ABSENT.search(_QUOTED.sub(" ", text))
    if m := re.match(r"\s*not\s+(?=[A-Z\d-])(.+)$", text, re.S):          # `not Error`, but `not found` may be what the page says
        return [_SHOWN.sub("", m[1].strip())], False
    return [_SHOWN.sub("", bare(text))], True


def _nearest(want: str, lines: list[str]) -> str:
    """The line of the page most like the one that was looked for: often only a letter or the format of a number differs."""
    best = max(lines[:500], key=lambda x: SequenceMatcher(None, want, x[:200].lower()).ratio(), default="")
    return " ".join(best.split())[:120] if best and SequenceMatcher(None, want, best[:200].lower()).ratio() > 0.5 else ""


class _Page:
    def __init__(self, ws) -> None:
        self.ws, self.n, self.waiting = ws, 0, {}
        self.errors: list[str] = []
        self.failed: list[str] = []
        self.dialogs: list[str] = []
        self.open: set[str] = set()                     # requests that are still running
        self.asked: dict[str, str] = {}                 # request -> "POST /api/x"
        self.sent: list[str] = []                       # what the scripts sent, with the answer
        self.loads = 0
        self.status, self.away = 0, ""
        self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            while True:
                m = json.loads(await self.ws.recv_text())
                if "id" in m:
                    if (f := self.waiting.pop(m["id"], None)) and not f.done():
                        f.set_result(m)
                    continue
                self._heard(m.get("method", ""), m.get("params") or {})
        except (WebSocketClosed, OSError, asyncio.IncompleteReadError, ValueError) as exc:
            for f in self.waiting.values():
                if not f.done():
                    f.set_exception(RuntimeError(f"the browser closed ({type(exc).__name__})"))

    def _heard(self, what: str, p: dict) -> None:
        if what == "Runtime.exceptionThrown":
            d = p["exceptionDetails"]
            text = (d.get("exception") or {}).get("description") or d.get("text", "")
            where = f" ({d['url'].rsplit('/', 1)[-1]}:{d.get('lineNumber', 0) + 1})" if d.get("url") and "\n" not in text else ""
            self._add(self.errors, "\n".join(text.splitlines()[:3]) + where)
        elif what == "Runtime.consoleAPICalled" and p.get("type") == "error":
            self._add(self.errors, "console.error: " + " ".join(str(a.get("value", a.get("description", ""))) for a in p.get("args", []))[:300])
        elif what == "Log.entryAdded" and p["entry"].get("level") == "error" and p["entry"].get("source") != "network":
            self._add(self.errors, p["entry"].get("text", "")[:300])
        elif what == "Network.requestWillBeSent":
            self.open.add(p["requestId"])
            u = urlparse(p["request"]["url"])
            self.asked[p["requestId"]] = f"{p['request']['method']} {u.path}" + ("?" + u.query if u.query else "")
        elif what == "Network.responseReceived":
            r = p["response"]
            if p.get("type") == "Document":
                self.status, self.loads = r.get("status", 0), self.loads + 1
            elif p.get("type") in ("XHR", "Fetch"):
                self.sent.append(f"{self.asked.get(p['requestId'], '')[:120]} -> {r.get('status', 0)}")
            if r.get("status", 0) >= 400 and not r["url"].endswith("/favicon.ico"):
                self._add(self.failed, f"{r['status']} {r['url'][:200]}")
        elif what in ("Network.loadingFinished", "Network.loadingFailed"):
            self.open.discard(p["requestId"])
            if what.endswith("Failed") and not p.get("canceled"):
                self._add(self.failed, p.get("errorText", "") + (f" ({p['blockedReason']})" if p.get("blockedReason") else ""))
        elif what == "Page.javascriptDialogOpening":
            self._add(self.dialogs, f"{p.get('type')}: {p.get('message', '')[:200]}")
            asyncio.get_running_loop().create_task(self.cdp("Page.handleJavaScriptDialog", accept=True))
        elif what == "Fetch.requestPaused":             # the page itself may not leave this computer or workspace
            url = p["request"]["url"]
            parsed = urlparse(url)
            if parsed.scheme in ("http", "https"):
                ok = (parsed.hostname or "").lower() in LOCAL
            elif parsed.scheme == "file":
                try:
                    from urllib.request import url2pathname
                    fp = Path(url2pathname(parsed.path)).resolve()
                    ok = fp.is_relative_to(workspace.current().root.resolve()) and fp.suffix.lower() in (".html", ".htm", ".svg", ".css", ".js", ".mjs", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".woff2", ".json")
                except Exception:
                    ok = False
            else:
                ok = parsed.scheme in ("data", "blob", "about")
            self.away = self.away if ok else url[:200]
            asyncio.get_running_loop().create_task(self.cdp("Fetch.continueRequest", requestId=p["requestId"]) if ok else
                                                   self.cdp("Fetch.failRequest", requestId=p["requestId"], errorReason="BlockedByClient"))

    @staticmethod
    def _add(to: list[str], text: str) -> None:
        if text.strip() and text not in to and len(to) < 15:
            to.append(text)

    async def cdp(self, method: str, **params: Any) -> dict:
        self.n += 1
        self.waiting[self.n] = f = asyncio.get_running_loop().create_future()
        await self.ws.send_json({"id": self.n, "method": method, "params": params})
        m = await within(f, 20)
        if "error" in m:
            raise RuntimeError(m["error"].get("message", "the browser refused"))
        return m.get("result") or {}

    async def js(self, code: str) -> Any:
        r = await self.cdp("Runtime.evaluate", expression=f"{_IN_PAGE};{code}", returnByValue=True, awaitPromise=True)
        if d := r.get("exceptionDetails"):
            raise RuntimeError((d.get("exception") or {}).get("description", "script error")[:200])
        return r.get("result", {}).get("value")

    async def calm(self, most: float = 5.0) -> None:
        """Until nothing is loading and the page stands still for a moment."""
        end, last, still = time.monotonic() + most, None, 0
        while time.monotonic() < end and still < 3:
            await asyncio.sleep(0.12)
            try:
                now = await self.js("document.readyState === 'loading' ? Math.random() : __swax.state()")
            except RuntimeError:                        # between two pages
                now = None
            still = still + 1 if now is not None and now == last and not self.open else 0
            last = now

    async def seen(self, code: str, good: Callable[[Any], bool]) -> Any:
        """What `code` gives, as soon as it is good, or what it gives after a few seconds. A person waits for a list that is still coming too."""
        end = time.monotonic() + APPEARS_WITHIN
        while True:
            got = await self.js(code)
            if good(got) or time.monotonic() > end:
                return got
            await asyncio.sleep(0.15)

    async def step(self, text: str) -> str:
        m = _STEP.match(text)
        if not m:
            raise ValueError("a step is one of: click \"Text\" | type \"Field\" = value | press Enter | wait 500 | expect \"Text\" | goto /path")
        do, rest = m[1].lower(), m[2]
        do = "type" if do in ("select", "choose", "fill") else do
        if do == "click" and (of := re.match(r"""\s*(["']).+?\1\s+(?:in|from)\s+(?:the\s+)?([^=]+)$""", rest, re.S)) and await self.js(f"__swax.find({json.dumps(_name(of[2]))}, true)?.tagName === 'SELECT'"):
            do = "type"                                 # a choice of a list is not on the page to be clicked
        if do == "wait":
            await asyncio.sleep(min(float(re.sub(r"[^\d.]", "", rest) or 500) / 1000, 5))
            return "ok"
        if do == "expect":
            await self.calm()
            if _ALERT.match(rest) and self.dialogs:
                return f"ok: {self.dialogs[-1]}"
            names, there = _wanted(rest)
            want = {n: " ".join(n.split()).lower() for n in names}
            def has(shown: str, w: str) -> bool:            # an alert was on the screen too, and has been answered since
                return w in shown or there and any(w in " ".join(d.split()).lower() for d in self.dialogs)
            shown = await self.seen("((document.body || document.documentElement)?.innerText || (document.documentElement?.textContent || '')).replace(/\\s+/g, ' ').toLowerCase()", lambda shown: all(has(shown, w) is there for w in want.values()))
            wrong = [n for n, w in want.items() if has(shown, w) is not there]
            if not wrong:
                return "ok" if there else "ok, the page does not show it"
            which = " and ".join(f'"{n}"' for n in wrong)
            near = _nearest(want[wrong[0]], await self.js(_LINES)) if there else ""
            raise ValueError(f"the page does not show this: {which}" + (f". Closest on the page: \"{near}\"" if near else "") if there else f"the page still shows {which}")
        if do == "goto":
            target_url = await self.js(f"new URL({json.dumps(bare(rest))}, location.href).href")
            parsed_t = urlparse(target_url)
            if parsed_t.scheme == "file":
                from urllib.request import url2pathname
                fp = Path(url2pathname(parsed_t.path)).resolve()
                if not fp.is_relative_to(workspace.current().root.resolve()) or fp.suffix.lower() not in (".html", ".htm", ".svg"):
                    raise ValueError("goto can only open local http(s) URLs or .html/.htm/.svg files inside the project")
            elif parsed_t.scheme in ("http", "https") and (parsed_t.hostname or "").lower() not in LOCAL:
                raise ValueError("goto is only for pages of this computer (http://127.0.0.1:PORT)")
            await self.cdp("Page.navigate", url=target_url)
            await self.calm()
            return "ok"
        if do == "click":                               # before the page is looked at: what comes while waiting is not the work of the click
            spot = await self.seen(f"__swax.spot({json.dumps(_name(rest))})", lambda x: x is not None and not x["off"] and not x["under"])
            if spot is None and (wrong := misread(_name(rest))) != _name(rest):     # the page shows it garbled: that is said below
                spot = await self.js(f"__swax.spot({json.dumps(wrong)})")
            if (spot is None or spot["inside"]) and (where := await self.js(f"__swax.choice({json.dumps(_name(rest))})")):
                raise ValueError(f'it is a choice in the list "{where}". Choose it with: type "{where}" = {_name(rest)}')
            if spot is None:
                raise ValueError(f"nothing to click has this name (see 'To click' below)")
            if spot["off"]:
                raise ValueError("it is there, but turned off (disabled)")
            if spot["under"]:
                raise ValueError(f"it is there, but {spot['under']} lies over it, so a person can't click it")
        before, errors, sent, loads = await self.js("__swax.state()"), len(self.errors), len(self.sent), self.loads
        shown, was = set(await self.js(_LINES)), await self.js("(__swax.refused.length = 0, location.href)")
        if do == "type":
            field, value = _pair(rest)
            got = await self.seen(f"__swax.put({json.dumps(field)}, {json.dumps(value)})", lambda x: x is not None)
            if got is None and value.strip() and (got := await self.js(f"__swax.put({json.dumps(value)}, {json.dumps(field)})")) is not None and not got.get("bad"):
                return f'ok, into the field "{value}" (write it as: type "{value}" = {field[:60]})'
            if got is None:
                raise ValueError(f"no field has this name (see 'Fields' below)")
            if got.get("bad"):
                raise ValueError(got["bad"])
            await asyncio.sleep(0.05)
            return "ok"
        if do == "press":
            key, code, sign = _KEYS.get(bare(rest).lower(), ("", 0, ""))
            if not key:
                raise ValueError("press knows Enter, Escape and Tab")
            for kind in ("keyDown", "keyUp"):
                await self.cdp("Input.dispatchKeyEvent", type=kind, key=key, code=key, windowsVirtualKeyCode=code, **({"text": sign} if sign and kind == "keyDown" else {}))
        else:
            for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
                await self.cdp("Input.dispatchMouseEvent", type=kind, x=spot["x"], y=spot["y"], **({} if kind == "mouseMoved" else {"button": "left", "clickCount": 1}))
        await self.calm()
        if len(self.errors) > errors:
            return f"⚠ this caused an error in the page: {self.errors[errors].splitlines()[0]}"
        if refused := await self.js("__swax.refused"):
            return f"the form was not sent, the browser refuses it: {' | '.join(refused[:5])}"
        now = await self.js("location.href")
        if self.loads > loads and urlparse(now).query and urlparse(now).query != urlparse(was).query and "=" in urlparse(now).query and urlparse(now).path == urlparse(was).path:
            return (f"⚠ the browser itself sent the form and loaded the page again: its fields are now in the address ({now[:160]}). No script handled it (its submit handler is not "
                    "connected, or failed), so most likely nothing was saved")
        new = [x for x in await self.js(_LINES) if x not in shown]
        if do == "click" and spot["sends"] and (self.loads > loads or any(not x.startswith("GET ") for x in self.sent[sent:])):
            return (f"⚠ this button has no type=\"button\", so pressing it also sent the form around it ({', '.join(self.sent[sent:][:4]) or 'the page loaded again'}), "
                    "though the form has its own button for that. If a person only chooses something here, that is a mistake in the page")
        told = [*(["the page loaded again"] if self.loads > loads else []), *([f"sent {', '.join(self.sent[sent:][:4])}"] if len(self.sent) > sent else []),
                *(["new on the page: " + " | ".join(new)[:240]] if new else [])]
        if told:
            return "ok, " + "; ".join(told)
        if do == "click" and spot["chosen"] and await self.js("__swax.state()") == before:
            return "ok, it was chosen already"
        return "ok" if do == "press" or await self.js("__swax.state()") != before or self.dialogs else "⚠ nothing on the page changed"


def _port(file: Path) -> str:
    """The port that the browser has written down, or "" while it is still writing: Windows refuses to read the file then."""
    try:
        lines = file.read_text().split()
    except OSError:
        return ""
    return lines[0] if len(lines) > 1 else ""


async def _look(url: str, steps: list[str], width: int, picture: Path, profile: str, browser: str) -> str:
    args = [browser, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check", "--disable-extensions",
            "--disable-background-networking", "--disable-sync", "--mute-audio", "--hide-scrollbars", f"--window-size={width},900", "about:blank"]
    if hasattr(os, "geteuid") and os.geteuid() == 0:        # Chrome refuses to start for root otherwise
        args.insert(1, "--no-sandbox")
    from swarm.security.sandbox import scrub_env
    proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=scrub_env(),
                            **({"creationflags": 0x08000000} if os.name == "nt" else {"start_new_session": True}))
    ws = None
    try:
        port_file, end = Path(profile) / "DevToolsActivePort", time.monotonic() + 25
        while not (port := _port(port_file)):
            if proc.poll() is not None and os.name != "nt" or time.monotonic() > end:
                raise RuntimeError("the browser did not start")
            await asyncio.sleep(0.1)
        direct = build_opener(ProxyHandler({}))
        pages = json.loads(await asyncio.to_thread(lambda: direct.open(f"http://127.0.0.1:{port}/json", timeout=10).read()))
        ws = await ws_connect(next(p for p in pages if p["type"] == "page")["webSocketDebuggerUrl"])
        page = _Page(ws)
        for domain in ("Page", "Runtime", "Network", "Log"):
            await page.cdp(f"{domain}.enable")
        await page.cdp("Fetch.enable", patterns=[{"urlPattern": "*", "resourceType": "Document"}])
        await page.cdp("Emulation.setDeviceMetricsOverride", width=width, height=900, deviceScaleFactor=1, mobile=width < 600)
        went = await page.cdp("Page.navigate", url=url)
        if went.get("errorText"):
            return (f"Error: {url} does not open ({went['errorText']}). Is the server running? Start it with bash_background, wait until it answers, then try again.")
        await page.calm()
        done, stopped = [], False
        for n, text in enumerate(steps[:MOST_STEPS], 1):
            if stopped and not re.match(r"\s*expect\b", text, re.I):       # a check changes nothing: those that follow are still made
                done.append(f"(the other {len(steps) - n + 1} steps were not done)")
                break
            try:
                said = await page.step(text)
            except (ValueError, RuntimeError, TimeoutError) as exc:
                said, stopped = f"FAILED: {exc or 'no answer'}", True
                if n == 1 and "has this name" in said:
                    said += ". Each call starts with a fresh browser: if you must log in first, do it in the same call"
            done.append(f"{n}. {text.strip()[:120]} -> {said}")
            if stopped and not re.match(r"\s*expect\b", text, re.I):
                done += [f"(the other {len(steps) - n} steps were not done)"] if len(steps) > n else []
                break
        shot = await page.cdp("Page.captureScreenshot", format="jpeg", quality=80)
        picture.parent.mkdir(parents=True, exist_ok=True)
        picture.write_bytes(base64.b64decode(shot["data"]))
        see = await page.js("({title: document.title, url: location.href, text: ((document.body || document.documentElement)?.innerText || (document.documentElement?.textContent || '')).replace(/[ \\t]+/g, ' ').replace(/\\n\\s*\\n+/g, '\\n').trim(), "
                            "fields: __swax.names(true), press: __swax.names(false), wide: (document.documentElement?.scrollWidth || 0) - innerWidth})")
        out = [f"{see['url']} \"{see['title']}\" at {width} px" + (f", status {page.status}" if page.status else "")]
        out += done
        if page.errors:
            out += ["⚠ Errors in the page:", *(f"- {e}" for e in page.errors)]
        if page.failed:
            out += ["⚠ Requests that failed:", *(f"- {e}" for e in page.failed)]
        if page.dialogs:
            out += ["Dialogs (answered with OK):", *(f"- {d}" for d in page.dialogs)]
        if page.away:
            out.append(f"The page wanted to leave this computer for {page.away}. That was not done.")
        if see["wide"] > 2:
            out.append(f"⚠ The page is {see['wide']} px wider than the window: it scrolls sideways.")
        if broken := garbled(see["text"]):
            out.append(f"⚠ Letters come out wrong: {broken}. The browser was not told that the page is UTF-8. Send Content-Type: text/html; charset=utf-8, and put <meta charset=\"utf-8\"> first in the head.")
        out.append("It shows:\n" + (see["text"][:MOST_TEXT] + (" …" if len(see["text"]) > MOST_TEXT else "") or "⚠ nothing: the page is empty"))
        out.append(f"Fields: {' | '.join(see['fields']) or 'none'}\nTo click: {' | '.join(see['press']) or 'none'}\nPicture: {picture}")
        return "\n".join(out)
    finally:
        if "page" in locals() and getattr(page, "reader", None) is not None:
            page.reader.cancel()
        if ws is not None:
            try:
                await within(ws.send_json({"id": 0, "method": "Browser.close"}), 2)
                await asyncio.to_thread(proc.wait, 4)
            except Exception:
                pass
            try:
                await within(ws.close(), 2)
            except Exception:
                pass
        from swarm.tools.local import _kill_tree
        _kill_tree(proc)


def open_page(url: str, steps: list[str] | None = None, width: int = 1280) -> str:
    """See open_page in toolbox.py."""
    try:
        target = address(url)
    except ValueError as exc:
        return f"Error: {exc}"
    browser = find_browser()
    if not browser:
        return ("Error: there is no Chrome, Edge or Chromium on this computer (SWAX_BROWSER can name one), so the page could not be looked at. "
                "Tell the user that it was not tried in a browser.")
    from swarm.context import scratch
    picture = Path(scratch.session_dir()) / f"page-{time.strftime('%H%M%S')}.jpg"
    profile = tempfile.mkdtemp(prefix="swax-browser-")

    async def look() -> str:
        return await within(_look(target, [str(s) for s in steps or []], max(320, min(int(width), 2560)), picture, profile, browser), MOST_SECONDS)
    try:
        return asyncio.run(look())
    except TimeoutError:
        return f"Error: the page was not ready within {MOST_SECONDS} seconds"
    except (RuntimeError, OSError, WebSocketClosed, StopIteration) as exc:
        return f"Error: the browser did not work: {exc}"
    finally:
        for _ in range(10):                             # Windows holds the files for a moment
            shutil.rmtree(profile, ignore_errors=True)
            if not os.path.exists(profile):
                break
            time.sleep(0.2)
