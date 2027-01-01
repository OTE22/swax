"""What swax asks in the terminal: may it do this, a question of the model, a request from the Swax Network.

    a question ──▶ shown above the input line ──▶ the next line typed answers it: y, a, n, a number, own words

One at a time, oldest first: the next one is shown when the one before is answered, so a "y" can't reach a question
that nobody has seen. It opens no windows. While a chat with a friend is open, what is typed goes to the friend, so an
answer needs a / in front there. The commands with an id (/permissions allow-once <id>, /net send <id>) work as well.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from swarm.cli import gui as ui
from swarm.within import within

JUST_NOW = 0.8                  # seconds in which Enter was meant for something else
PERMISSION_SECONDS = 3600.0     # the person may be away from the keyboard for a while
NETWORK_SECONDS = 600.0
SAME = {"yes": "y", "ok": "y", "allow": "y", "accept": "y", "نعم": "y", "no": "n", "deny": "n", "decline": "n", "لا": "n", "always": "a"}
MOST = 6_000                    # characters of a command that are shown; the start and the end, never only the start


@dataclass
class Question:
    label: str                                              # in front of the input line
    title: str
    text: str
    words: dict[str, tuple[str, str]]                       # what is typed: (what it means, the command that does it)
    done: asyncio.Future
    notes: tuple[str, ...] = ()
    own: Callable[[str], str] | None = None                 # the command for own words, typed as /answer <text>
    danger: bool = False
    options: tuple[str, ...] = ()
    shown: float = field(default=0.0, compare=False)

    def hint(self, slash: str = "") -> str:
        said = [f"{slash}{word} {means}" for word, (means, _) in self.words.items() if means]
        if self.own is not None:
            said.append("/answer <text> your own words")
        return "  ·  ".join(said)

    def command(self, line: str, chatting: bool = False) -> str | None:
        """What this line asks for, if it is an answer."""
        line = line.strip()
        explicit = line.lower().startswith("/answer ")
        if chatting and not line.startswith("/"):
            return None
        word = line[8:].strip() if explicit else line.removeprefix("/")
        key = word.lower().rstrip(".!")
        if found := self.words.get(SAME.get(key, key)):
            return found[1]
        return self.own(word) if explicit and word and self.own is not None else None

    @property
    def fresh(self) -> bool:
        return time.monotonic() - self.shown < JUST_NOW


def _whole(text: str) -> str:
    """All of it, with nothing in it that could hide a part: no terminal codes, no change of direction."""
    text = "".join(c if c.isprintable() or c in "\n\t" else "\N{REPLACEMENT CHARACTER}" for c in text.replace("\r\n", "\n"))
    if len(text) > MOST:
        half = MOST // 2
        text = f"{text[:half]}\n\n… {len(text) - MOST:,} characters are not shown here …\n\n{text[-half:]}"
    return text


class Questions:
    """Lives on the agent's loop. `now` and `answer` are for the thread that reads the keyboard."""

    def __init__(self, chatting: Callable[[], bool] = lambda: False):
        self.chatting = chatting
        self._waiting: list[Question] = []
        self.now: Question | None = None

    def add(self, question: Question) -> None:
        self._waiting.append(question)
        question.done.add_done_callback(lambda _: self._over(question))     # answered, too late, withdrawn or stopped
        if self.now is None:
            self._next()

    def _over(self, question: Question) -> None:
        if question in self._waiting:
            self._waiting.remove(question)
        if question is self.now:
            self._next()

    def _next(self) -> None:
        self.now = None
        q = next((q for q in self._waiting if not q.done.done()), None)
        if q is None:
            return
        q.shown = time.monotonic()
        more = len(self._waiting) - 1
        notes = (*q.notes, *((f"{more} more question{'s' if more > 1 else ''} after this one",) if more else ()))
        ui.show_question(q.title, _whole(q.text), q.options, notes, q.hint("/" if self.chatting() else ""), danger=q.danger)
        self.now = q

    def problem(self, line: str) -> str:
        """Why this line can't be sent now, or ""."""
        q = self.now
        return "This question just appeared. Read it, then answer." if q and q.fresh and q.command(line, self.chatting()) is not None else ""

    def answer(self, line: str) -> str | None:
        """The command that carries out this answer, "" when it is done already, None when the line is no answer."""
        q = self.now
        command = q.command(line, self.chatting()) if q else None
        if q is None and line.strip().lower() in ("/y", "/a", "/n", "/answer"):
            ui.info("No question is waiting for an answer.")
            return ""
        if command is not None and self.problem(line):
            ui.warn(self.problem(line))
            return ""
        if command is not None and isinstance(q, _Asked):
            q.give(command)
            return ""
        return command

    # ------------------------------------------------- what can be asked ---

    def permission(self, req, done: asyncio.Future) -> None:
        a = req.assessment
        danger = bool(a.dangerous_reason or a.outside_workspace or a.sensitive_file)
        does = {"exec": "run this", "write": "change this", "read": "read this"}.get(a.category, "do this")
        titles = {"more_files": "swax wants to go on editing", "start_docker": "swax wants to start Docker",
                  "leave_sandbox": "swax wants to run one command outside the sandbox", "sandbox_network": "swax wants the network for a command in the sandbox"}
        words = {"y": ("allow once", f"/permissions allow-once {req.req_id}")}
        if not danger and not a.once:
            words["a"] = ("allow until swax closes", f"/permissions allow-session {req.req_id}")
            if req.tool != "more_files":
                words["s"] = ("always in this project", f"/permissions allow-always {req.req_id}")
        words["n"] = ("no", f"/permissions deny-req {req.req_id}")
        rule = () if danger or a.once or req.tool == "more_files" else (f"a and s allow: {a.suggested_rule}",)
        self.add(Question("allow?", titles.get(req.tool, f"swax wants to {does} ({req.tool})"), a.target or str(req.args), words, done,
                          (f"Why it asks: {req.reason}", *rule), danger=danger))

    async def ask_user(self, asked) -> str | None:
        """A question of the model (tools/ask.py). None when the user skips it."""
        done: asyncio.Future = asyncio.get_running_loop().create_future()
        self.add(_Asked("your answer", "swax has a question", asked.text, {}, done, options=asked.options))
        try:
            return await within(done, PERMISSION_SECONDS)
        except TimeoutError:
            return None

    def network(self, kind: str, d: dict, done: asyncio.Future) -> None:
        rid = d["req_id"]
        no = ("no", f"/net decline {rid}")
        if kind == "net_confirm_outbound":
            removed = (f"Removed before sending: {', '.join(d['redactions'])}",) if d.get("redactions") else ()
            q = Question("send?", f"Send this to {d['to']}?", d["question"], {"y": ("send it", f"/net send {rid}"), "n": no}, done, removed)
        elif kind == "net_confirm_inbound":
            q = Question("question from a friend", f"{d['from']} asks", d["question"], {
                "y": ("let your agent write an answer, without your files", f"/net draft {rid}"),
                "f": ("the same, and it may read this project (not .env, keys or ignored files)", f"/net draft {rid} --files"),
                "n": no}, done, ("You see the answer before it is sent.",), own=lambda text: f"/net reply {rid} {text}")
        elif kind == "net_confirm_reply":
            seen = d.get("files") or []
            read = (f"Read for this: {', '.join(seen[:8])}{f' and {len(seen) - 8} more' if len(seen) > 8 else ''}",) if seen else ()
            q = Question("send the answer?", f"Send this answer to {d['from']}?", d["draft"], {"y": ("send it", f"/net approve {rid}"), "n": no}, done,
                         read, own=lambda text: f"/net reply {rid} {text}")
        elif kind == "net_confirm_greet":
            q = Question("friend request", f"{d['from']} ({d.get('role', 'dev')}) wants to be your friend", d.get("intro") or "(no message)",
                         {"y": ("accept", f"/net accept-friend {rid}"), "n": no}, done, (f"Never want to hear from them: /net block {d['from']}",))
        else:                                                                   # net_confirm_loan
            want = f"{d['asked']:,} tokens" if d["asked"] else "some tokens (you choose how many)"
            over = (f"That is over what your daily limit still allows ({d['room']:,}).",) if (d["asked"] or 0) > d["room"] else ()
            q = Question("lend tokens?", f"{d['from']} wants to borrow {want}", f"Their requests would run on your account, with {d['model']}.",
                         {"y": (f"lend {d['suggested']:,}", f"/borrow approve {rid}"), "n": ("no", f"/borrow decline {rid}")}, done,
                         (*over, f"Another amount: /borrow approve {rid} <tokens> [--calls N]", "Check that your AI provider allows sharing."))
        self.add(q)


class _Asked(Question):
    """A question of the model: a number picks an answer, `skip` skips, everything else is the answer."""

    def hint(self, slash: str = "") -> str:
        if slash:
            return "/answer <number or your own words>  ·  /answer skip"
        return ("a number, or " if self.options else "") + "your own words  ·  skip"

    def command(self, line: str, chatting: bool = False) -> str | None:
        line = line.strip()
        if line.lower().startswith("/answer "):
            line = line[8:].strip()
        elif chatting or line.startswith("/"):
            return None
        return line or None

    def give(self, line: str) -> None:
        n = int(line) if line.isdecimal() else 0
        said = None if line.lower() == "skip" else self.options[n - 1] if 1 <= n <= len(self.options) else line
        self.done.get_loop().call_soon_threadsafe(lambda: self.done.done() or self.done.set_result(said))
