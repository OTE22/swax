"""/chat: talk to a friend on the Swax Network by just typing.

Messages are the network's sealed notes: only friends, end-to-end encrypted, and they wait up to 24
hours for someone who is offline. What a friend writes is only shown on screen. It never reaches the
agent or its history, so a message can't make this PC do anything. Chats are not saved to disk.

Agents take part only when a person calls them, and a person approves every word they send:
    @me <request>       our agent drafts a message. It lands in the input line, to edit and send, or not.
    @agent <question>   the friend's agent drafts an answer in its sandbox, and the friend approves it.
"""

from __future__ import annotations

import re
from collections import Counter, deque

from swarm.cli import gui as ui

MAX_CHARS = 10_000
CALL = re.compile(r"@(me|agent)(?:[:,]\s*|\s+|$)(.*)", re.IGNORECASE | re.DOTALL)
# The friend isn't named: that would go to the AI provider.
DRAFT_PROMPT = """Write a chat message that I will send to a colleague. What it should say or explain:

{request}

You may read files to get the facts right, but don't change anything. Your whole final answer is the message
itself: plain text, short, no comments to me. Leave out passwords, keys and personal data."""
KEEP = 50                   # messages remembered per friend, for this session


class Chat:
    def __init__(self, runner):
        self.runner = runner
        self.peer: str | None = None                        # full address of the friend being talked to
        self.unread: Counter[str] = Counter()
        self._log: dict[str, deque[tuple[bool, str, str]]] = {}     # address -> (mine, who, text)
        self.draft: tuple[str, str] | None = None           # (address, text): written by our agent, not sent
        self._offered = ""                                  # the draft that was put in the input line
        self.on_draft = lambda: None                        # set by the prompt: a draft is ready to be shown
        self._told_away: set[str] = set()
        self._kept: deque[tuple[str, str]] = deque()        # (address, text): typed while reconnecting

    def _friends(self):
        node = self.runner.network
        if node is not None:
            return node.friends
        from swarm.net.social import FriendStore
        return FriendStore()

    def short(self, address: str) -> str:
        """@walid, or the full address if two friends use that name."""
        name = address.partition("#")[0]
        same = [a for a in self._friends().friend_addresses() if a.startswith(f"{name}#")]
        return name if same in ([], [address]) else address

    @property
    def name(self) -> str:
        return self.short(self.peer) if self.peer else ""

    def _remember(self, address: str, mine: bool, who: str, text: str) -> None:
        self._log.setdefault(address, deque(maxlen=KEEP)).append((mine, who, text))

    # -------------------------------------------------------------- commands

    def open(self, name: str) -> bool:
        friends = self._friends()
        address = friends.resolve(name)
        if not friends.is_friend(address):
            ui.warn(f"{ui.escape(str(address))} is not your friend yet. Send a request with /net greet {ui.escape(str(address))}, or see /net friends.")
            return False
        self.peer = address
        who = self.name
        earlier = self._log.get(address)
        ui.ok(f"Chatting with {ui.escape(str(who))}. Everything you type goes to them, not to your agent. /chat off to leave.")
        ui.info("@me <request>: your agent drafts a message for you · @agent <question>: their agent answers, if they approve")
        for mine, author, text in list(earlier or ())[-10:]:
            ui.show_chat(author, text, mine=mine)
        self.unread.pop(address, None)
        node = self.runner.network
        if node is None or not node.connected:
            ui.warn(self.runner._net_offline())
        return True

    def close(self) -> bool:
        if self.peer is None:
            return False
        ui.ok(f"Left the chat with {ui.escape(str(self.name))}. What you type goes to your agent again.")
        self.peer = None
        return True

    def show_friends(self) -> None:
        known = self._friends().friend_addresses()
        if not known:
            ui.info("No friends yet. Type /net invite and send them the line it shows, or paste the line they sent you.")
            return
        ui.show_chat_friends([
            (self.short(address), self.unread.get(address, 0), address == self.peer)
            for address in known
        ])

    # ---------------------------------------------------------------- agents

    def call_agent(self, line: str, start) -> bool:
        """Handle '@me ...' and '@agent ...'. False if the line is an ordinary message."""
        call = CALL.fullmatch(line)
        if call is None or self._is_offered(line):
            return False
        which, text = call[1].lower(), call[2].strip()
        if not text:
            ui.warn("Usage: @me <what your agent should write> | @agent <question for their agent>")
        elif which == "me":
            self._ask_mine(text, start)
        else:
            self._ask_theirs(text)
        return True

    def _ask_mine(self, request: str, start) -> None:
        if self.runner.busy:
            ui.warn("Your agent is still working on something. Try again when it's done, or use /stop.")
            return
        peer, who = self.peer, self.name
        ui.info(f"Your agent is writing a draft for {who}. Nothing is sent until you send it.")

        def done(future):
            try:
                text = (future.result() or "").strip()
            except Exception:
                text = ""
            if not text:
                ui.warn(f"There is no draft for {who}: your agent didn't finish.")
                return
            self.draft = (peer, text)
            if self.peer != peer:
                ui.info(f"Your draft for {who} is ready. /chat {who} shows it.")
            elif ui.INTERACTIVE:
                ui.info(f"Draft for {who}: press Enter to send it, change it first, or clear the line to drop it.")
            else:
                ui.info(f"Draft for {who} is ready: /chat send | /chat drop")
            self.on_draft()
        start(DRAFT_PROMPT.format(request=request))
        self.runner._future.add_done_callback(done)

    def take_draft(self) -> str:
        """The draft for the friend being talked to, once, for the input line."""
        if self.draft is None or self.draft[0] != self.peer:
            return ""
        self._offered = self.draft[1]
        self.draft = None
        return self._offered

    def _is_offered(self, line: str) -> bool:
        """True if this line is our agent's draft, maybe edited. One that starts with / or @ is still a message."""
        return bool(self._offered) and line.split(None, 1)[0] == self._offered.split(None, 1)[0]

    def is_message(self, line: str) -> bool:
        return self.peer is not None and (not line.startswith("/") or self._is_offered(line))

    def forget_offer(self) -> None:
        self._offered = ""

    def send_draft(self, send) -> bool:
        """/chat send. False if there is none. One that could not be sent stays."""
        if self.draft is None or self.draft[0] != self.peer:
            return False
        draft, self.draft = self.draft, None
        if send(draft[1]) is None and (not self._kept or self._kept[-1] != draft):
            self.draft = self.draft or draft
            ui.info("Your draft is still there: /chat send tries again, /chat drop removes it.")
        return True

    def _ask_theirs(self, question: str) -> None:
        peer, who = self.peer, self.name
        try:
            future = self.runner.net_ask_agent(peer, question)
        except Exception as exc:
            ui.warn(f"Not sent to {who}: {ui.escape(str(exc))}")
            return
        self._remember(peer, True, "you → their agent", question)
        ui.info(f"Asked for {who}'s agent. {who} decides, and checks the answer first, so it can take a few minutes.")

        def done(f):
            try:
                res = f.result()
            except Exception as exc:
                res = {"error": str(exc) or type(exc).__name__}
            if res.get("redactions"):
                ui.warn(f"Removed before sending: {', '.join(res['redactions'])}.")
            if "answer" not in res:
                ui.warn(f"No answer from {who}'s agent. {ui.escape(str(res['error']))}")
                return
            label = {True: f"{who}'s agent", False: who}.get(res["drafted"], f"{who} or their agent")
            self.receive(peer, res["answer"], label)
        future.add_done_callback(done)

    # -------------------------------------------------------------- messages

    def say(self, text: str):
        """Send without waiting, so the input line stays usable. Returns the future."""
        peer, who = self.peer, self.name
        if len(text) > MAX_CHARS:
            ui.warn(f"Not sent: that is {len(text):,} characters, and the limit is {MAX_CHARS:,}.")
            return None
        node = self.runner.network
        if node is not None and not node.connected and node.reconnecting and len(self._kept) < KEEP:
            self._remember(peer, True, "you", text)
            self._kept.append((peer, text))
            if len(self._kept) == 1:
                ui.info(f"The connection is down. This goes to {who} as soon as it's back, if you keep swax open.")
            return None
        return self._send(peer, who, text)

    def _send(self, peer: str, who: str, text: str, *, again: bool = False):
        try:
            future = self.runner.net_say(peer, text)
        except Exception as exc:
            ui.warn(f"Not sent to {who}: {ui.escape(str(exc))}")
            return None
        if not again:
            self._remember(peer, True, "you", text)
        future.add_done_callback(lambda f: self._sent(f, peer, who, text))
        return future

    def send_kept(self) -> None:
        """We are connected again: send what was typed meanwhile, in order. Not to someone unfriended since."""
        kept, self._kept = self._kept, deque()
        for peer, text in kept:
            self._send(peer, self.short(peer), text, again=True)
        if kept:
            ui.info(f"Connected again. Sending {len(kept)} waiting message{'s' if len(kept) > 1 else ''}.")

    def _sent(self, future, peer: str, who: str, text: str) -> None:
        start = ui.escape(text[:60] + ("…" if len(text) > 60 else ""))
        try:
            res = future.result()
        except TimeoutError:
            ui.warn(f"The relay didn't confirm your message, so {who} may not have it: {start}")
            return
        except Exception as exc:
            ui.warn(f"Not sent to {who}: {ui.escape(str(exc) or type(exc).__name__)}. Your message was: {start}")
            return
        if res.get("redactions"):
            ui.warn(f"Removed before sending: {', '.join(res['redactions'])}.")
        if res.get("delivered"):
            self._told_away.discard(peer)
        elif not res.get("queued"):
            ui.warn(f"Not sent: {ui.escape(str(res.get('reason') or 'too many messages already wait'))} ({who}). Your message was: {start}")
        elif peer not in self._told_away:
            self._told_away.add(peer)
            ui.info(f"{who} is offline. Your messages wait for them for up to 24 hours.")

    def receive(self, sender: str, text: str, label: str = "") -> None:
        who = self.short(sender)
        self._remember(sender, False, label or who, text)
        if sender == self.peer:
            ui.show_chat(label or who, text)
            return
        self.unread[sender] += 1
        ui.show_chat(f"✉ {label or who}", text, hint=f"/chat {who} to answer")
