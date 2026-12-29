"""The Swax Network for an editor: what /net and /chat do in the terminal, over `swax --acp`.

One request, `_swax/net` {action, ...}, and one notification, `_swax/net`, that carries the whole state after
every change, so the editor only has to draw it. The rules are the terminal's: nothing connects before the
person says so, a person approves every answer that leaves, what others write is only shown and never reaches
the agent, and chats are not saved.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import time
import uuid
from collections import Counter, deque
from typing import Any, Callable

from swarm.net import iroh_line
from swarm.net import prefs as _prefs
from swarm.net.identity import whole_text
from swarm.net.social import FriendStore
from swarm.within import within

MAX_CHARS = 10_000
KEEP = 50                           # messages remembered per friend, for this session
ANSWER_SECONDS = 900.0              # people read, draft and review before they answer
DECIDE_SECONDS = 600.0
_LINE = r"(\S+)\s+(@[a-z0-9_-]+#[0-9a-f]+)(?:\s+--as\s+(\S+))?"
INVITE = re.compile(_LINE, re.IGNORECASE)
INVITE_INSIDE = re.compile(r"/net\s+join\s+" + _LINE, re.IGNORECASE)         # in the middle of a whole message

# What each button means at each stage. `answer` is the text the person wrote or changed.
DECISIONS: dict[str, dict[str, dict[str, Any]]] = {
    "outbound": {"accept": {"approved": True}, "decline": {"approved": False}},
    "inbound": {"draft": {"action": "draft"}, "draft-files": {"action": "draft", "files": True}, "accept": {"action": "manual"}, "decline": {"action": "decline"}},
    "reply": {"accept": {"approved": True}, "decline": {"approved": False}},
    "greet": {"accept": {"accepted": True}, "decline": {"accepted": False}, "block": {"accepted": False, "block": True}},
    "loan": {"accept": {"approved": True}, "decline": {"approved": False}},
}
TEXTS = ("to", "id", "text", "relay", "handle", "invite", "presence", "visibility", "topic", "tag", "choice", "intro", "reach")
ONE_AT_A_TIME = ("connect", "host", "join", "disconnect", "renew")      # they replace the connection


def _why(exc: BaseException) -> str:
    return str(exc) or ("no answer in time" if isinstance(exc, TimeoutError) else type(exc).__name__)


class PortTaken(OSError):
    pass


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:]


def _private(host: str | None) -> bool:
    try:
        return ipaddress.ip_address(host or "").is_private
    except ValueError:
        return False


class NetDesk:
    def __init__(self, hub, send: Callable[[dict[str, Any]], None]):
        self.hub, self.send = hub, send
        self.relay: Any = None                                  # a relay run by this process
        self.door: Any = None                                   # lets friends from other networks in to it
        self.lock = _prefs.WindowLock()
        self.log: dict[str, deque[dict[str, Any]]] = {}         # friend's address -> messages
        self.unread: Counter[str] = Counter()
        self.group: deque[dict[str, Any]] = deque(maxlen=20)    # questions to a topic or a council
        self.drafting: dict[str, str] = {}                      # request id -> who asked
        self.online: dict[str, dict[str, Any]] = {}             # peers seen at the last look
        self._say_lock = asyncio.Lock()
        self._line_lock = asyncio.Lock()
        self._sent_logs: dict[str, list[dict[str, Any]]] = {}   # what the editor already has
        self._tasks: set[asyncio.Task] = set()
        self._stop = hub.events.subscribe(self._on_event, session="network")

    # ----------------------------------------------------------------- state

    @property
    def node(self):
        return self.hub.network

    @property
    def _friends(self) -> FriendStore:
        return self.node.friends if self.node is not None else FriendStore()

    def short(self, address: str) -> str:
        """@walid, or the full address if two friends use that name."""
        name = address.partition("#")[0]
        same = [a for a in self._friends.friend_addresses() if a.startswith(f"{name}#")]
        return name if same in ([], [address]) else address

    def state(self, whole: bool = True) -> dict[str, Any]:
        """For the editor. Not `whole`: a friend's `log` is only there if it changed since the last time."""
        node, saved = self.node, _prefs.load()
        status = ("off" if node is None else "online" if node.connected
                  else "connecting" if node.reconnecting else "elsewhere" if node.replaced else "off")
        friends = []
        for rec in self._friends.describe():
            seen = self.online.get(rec["address"]) if status == "online" else None
            log = [dict(m) for m in self.log.get(rec["address"], ())]
            same = not whole and self._sent_logs.get(rec["address"]) == log
            self._sent_logs[rec["address"]] = log
            friends.append({
                "address": rec["address"], "name": self.short(rec["address"]), "role": rec.get("role", ""),
                "tags": (seen or rec).get("tags") or [], "status": seen["status"] if seen else "offline",
                "unread": self.unread[rec["address"]], **({} if same else {"log": log}),
            })
        return {
            "status": status, "handle": node.identity.handle if node else saved.handle,
            "address": node.identity.address if node else "", "relay": node.relay_url if node else saved.relay,
            "hosting": self.relay.port if self.relay else 0, "hosted": saved.hosted, "internet": iroh_line.available(),
            "reach": ("anywhere" if self.door else "here") if self.relay else "", "door": bool(self.door and self.door.online),
            "path": node.path if node else "", "friendly": iroh_line.relay_name(node.relay_url if node else saved.relay),
            "presence": node.status if node else "online", "visibility": node.visibility if node else saved.visibility,
            "friends": friends, "requests": self._requests(), "group": list(self.group),
            "drafting": [{"id": i, "from": self.short(who)} for i, who in self.drafting.items()],
        }

    def _requests(self) -> list[dict[str, Any]]:
        rows = []
        for req_id, (stage, p, _) in getattr(getattr(self.node, "confirm", None), "pending", {}).items():
            row: dict[str, Any] = {"id": req_id, "stage": stage}
            if stage == "outbound":
                row.update(to=[self.short(a.strip()) for a in p.to.split(",")], question=p.question,
                           tags=p.tags or [], removed=p.redactions)
            else:
                row.update({"from": p.sender, "name": self.short(p.sender), "friend": self._friends.is_friend(p.sender)})
            if stage in ("inbound", "reply"):
                row.update(question=p.question, tags=p.tags)
            if stage == "reply":
                row.update(draft=p.draft_answer, files=list(p.files_read))
            elif stage == "greet":
                row.update(intro=p.intro, role=p.sender_role, tags=p.sender_tags)
            elif stage == "loan":
                row.update(asked=p.asked or 0, suggested=p.suggested, room=p.room, model=p.model)
            rows.append(row)
        return rows

    def changed(self, **event: Any) -> None:
        """Tell the editor. `event` is something to point out: {kind: message | request | note, ...}."""
        self.send({"state": self.state(whole=False), **({"event": event} if event else {})})

    def _note(self, text: str, bad: bool = False) -> None:
        self.changed(kind="note", text=text, bad=bad)

    def _spawn(self, work) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ---------------------------------------------------------------- events

    def _receive(self, sender: str, text: str, by: str = "friend", answer: bool = False) -> None:
        if not self._friends.is_friend(sender):     # removed or blocked while this was on its way
            return
        self.log.setdefault(sender, deque(maxlen=KEEP)).append(
            {"id": uuid.uuid4().hex[:8], "mine": False, "by": by, "answer": answer, "text": text, "at": time.time()})
        self.unread[sender] += 1
        self.changed(kind="message", address=sender, name=self.short(sender))
        if sender not in self.online:               # they came after the last look
            self._spawn(self._look_again())

    def _on_event(self, e) -> None:
        d, kind = e.data, e.kind
        if kind == "net_connected":
            self._spawn(self._arrived(bool(d.get("inbox_count"))))
        elif kind == "net_connection_lost":
            if d.get("replaced"):
                self.lock.release()
            self.changed()
        elif kind == "net_disconnected" and d.get("refused"):
            self.lock.release()
            self._note(d["refused"], bad=True)
        elif kind == "net_note":
            self._receive(d["from"], d["text"])
        elif kind.startswith("net_confirm_"):
            self.drafting.pop(d["req_id"], None)
            self.changed(kind="request", stage=kind.removeprefix("net_confirm_"), name=self.short(str(d.get("from") or d.get("to") or "")))
        elif kind == "net_drafting":
            self.drafting[d["req_id"]] = d["from"]
            self.changed()
        elif kind == "net_draft_failed":
            self.drafting.pop(d["req_id"], None)
            self._note(f"Your agent couldn't write an answer for {self.short(d['from'])}: {d['reason']}", bad=True)
        elif kind == "net_friend_added":
            self._note(f"{self.short(d['from'])} accepted your friend request.")
            self._spawn(self._look_again())
        elif kind == "net_new_friend":
            self._spawn(self._look_again())
        elif kind == "net_reply_sent":
            self._note(f"Your answer was sent to {self.short(d['to'])}.")
        elif kind == "net_reply_failed":
            self._note(f"Your answer to {self.short(d['to'])} did not arrive: {d['reason']}", bad=True)
        elif kind == "net_claim_lost":
            self._note("Someone else is already answering that question, or it has expired.")
        elif kind == "net_direct_dropped":
            self._note(f"Ignored a message from {self.short(d['from'])}: {d['reason']}. Is the clock right on both PCs?", bad=True)
        elif kind == "net_loan_given":
            self._note(f"You lent {d['tokens']:,} tokens to {self.short(d['peer'])}.")
        elif kind in ("net_withdrawn", "net_disconnected", "net_request_declined", "net_reply_cancelled", "net_loan_over"):
            self.drafting.pop(str(d.get("req_id")), None)
            self.changed()

    async def _arrived(self, waiting: bool) -> None:
        """After (re)connecting: who is here, and what came while we were away."""
        for address, log in self.log.items():
            for entry in [m for m in log if m.get("sent") == "held"]:
                if self._friends.is_friend(address) and self.node is not None and self.node.connected:
                    self._say(address, entry)
        try:
            await self._look()
            for item in await self.node.fetch_inbox() if waiting else []:
                if item["kind"] == "note":
                    self._receive(item["from"], str(item["body"].get("text", "")))
                elif item["kind"] == "greet_accepted":
                    self._note(f"{self.short(item['from'])} accepted your friend request.")
        except (AttributeError, OSError, asyncio.TimeoutError):
            pass                                    # gone again; the relay keeps what we didn't fetch
        self.changed()

    async def _look(self) -> None:
        self.online = {p["address"]: p for p in await self._on().list_peers()}
        for address in self.online:                 # a swax that comes online takes what waits for it first
            for entry in self.log.get(address, ()):
                if entry.get("sent") == "waiting":
                    entry["sent"] = "yes"

    async def _look_again(self) -> None:
        try:
            await self._look()
        except (OSError, asyncio.TimeoutError):
            return
        self.changed()

    def _on(self):
        node = self.node
        if node is None or not node.connected:
            raise ConnectionError("You are not connected to the Swax Network."
                                  if node is None or not node.reconnecting else "No connection right now. swax keeps trying.")
        return node

    # --------------------------------------------------------------- actions

    async def handle(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("action")
        action = getattr(self, f"do_{name}", None)
        if action is None:
            raise ValueError(f"unknown network action {name!r}")
        for key in TEXTS:
            if params.get(key) is not None and not isinstance(params[key], str):
                raise ValueError(f"`{key}` must be text")
        params = {k: whole_text(v) if isinstance(v, str) else v for k, v in params.items() if v is not None}
        try:
            if name in ONE_AT_A_TIME:
                async with self._line_lock:
                    result = await action(params)
            else:
                result = await action(params)
        except KeyError as missing:
            raise ValueError(f"`{missing.args[0]}` is missing") from None
        return {**(result or {}), "state": self.state(whole=name == "state")}

    async def do_state(self, p) -> None:
        pass

    async def do_refresh(self, p) -> None:
        if self.node is not None and self.node.connected:
            self.lock.acquire()                     # free by now if we took over from another window
            await self._look()

    async def do_connect(self, p) -> dict[str, Any] | None:
        from swarm.net.identity import Identity, normalize_handle
        from swarm.net.node import QueueConfirmHandler, SwaxNode

        saved = _prefs.load()
        handle = normalize_handle(str(p.get("handle") or saved.handle))
        relay = str(p.get("relay") or (self.relay.url if self.relay else "") or os.environ.get("SWAX_RELAY") or "").strip()
        if not relay and saved.hosted:                          # last time the network ran here, so nothing would answer now
            if not self.lock.acquire() and not p.get("force"):
                return {"elsewhere": True}
            try:
                return await self.do_host({**p, "reach": saved.hosted})
            except PortTaken:                                   # it still runs, in another window
                pass
            except BaseException:
                self.lock.release()
                raise
        relay = relay or saved.relay
        if not relay:
            raise ValueError("Start a network here, or join one with an invitation.")
        if not self.lock.acquire() and not p.get("force"):
            return {"elsewhere": True}
        if self.node is not None:
            await self.node.disconnect()
        node = SwaxNode(self.hub, Identity.load_or_create(handle), relay_url=relay, tags=saved.tags, role=saved.role,
                        visibility=saved.visibility, confirm=QueueConfirmHandler(self.hub, timeout=DECIDE_SECONDS))  # type: ignore[arg-type]
        try:
            await within(node.connect(), 20)
        except (OSError, asyncio.TimeoutError) as exc:
            self.lock.release()
            if node.relay_url.startswith(iroh_line.SCHEME):
                raise ConnectionError(_sentence(_why(exc)) if not isinstance(exc, TimeoutError) else
                                      "Your friend's PC can't be reached. Is their swax open and their network started?") from None
            raise ConnectionError(f"Nothing answers at {node.relay_url} ({_why(exc)}). "
                                  "Check the address, and that the PC that runs the network is on.") from None
        # `auto` stays as it is: it makes the terminal connect by itself, which nobody asked for here.
        _prefs.update(handle=node.identity.handle, relay=node.relay_url,
                      hosted=("anywhere" if self.door else "here") if self.relay and node.relay_url == self.relay.url else "")
        return None

    async def do_host(self, p) -> dict[str, Any] | None:
        """Runs the network on this PC. `reach`: "here", for this local network, or "anywhere", over the internet too."""
        reach = p.get("reach") or "here"
        if reach not in ("here", "anywhere"):
            raise ValueError('`reach` must be "here" or "anywhere"')
        if reach == "anywhere" and not iroh_line.available():
            raise ValueError(iroh_line.MISSING)
        if self.relay is not None and reach != ("anywhere" if self.door else "here"):
            await self._unhost()
        await self.open_relay(p.get("port") or _prefs.load().host_port or 8765, reach == "anywhere")
        try:
            if reach == "anywhere" and self.door is None:
                door = iroh_line.Door(self.relay.port)
                try:
                    await door.open()
                except BaseException:
                    await door.close()
                    raise
                self.door = door
                door.changed = self.changed                     # so that the page says it at once
            res = await self.do_connect({**p, "relay": self.relay.url})
        except BaseException:
            await self._unhost()
            raise
        if res:                                     # another window is connected: don't leave a relay behind
            await self._unhost()
        return res

    async def open_relay(self, port: Any, only_door: bool = False) -> None:
        """`only_door`: other PCs come in over iroh, with its code, and not through the port, which has no password."""
        from swarm.net.relay import Relay
        if self.relay is None:
            try:
                port = int(port)
            except (TypeError, ValueError):
                port = 0
            if not 0 < port < 65536:
                raise ValueError("The port must be a number from 1 to 65535.")
            relay = Relay("127.0.0.1" if only_door else "0.0.0.0", port)
            try:
                await relay.start()
            except OSError as exc:
                raise PortTaken(f"Port {port} can't be used ({exc.strerror or exc}). A network may already be running on "
                              "this PC: connect to 127.0.0.1 instead, or choose another port.") from None
            self.relay = relay

    async def _unhost(self) -> None:
        relay, self.relay, door, self.door = self.relay, None, self.door, None
        if door is not None:
            await door.close()
        if relay is not None:
            await within(relay.close(), 5)

    async def do_disconnect(self, p) -> None:
        await self.leave()
        await self._unhost()

    async def leave(self) -> None:
        if self.node is not None:
            await self.node.disconnect()
        self.lock.release()
        self.online = {}
        self.drafting.clear()

    async def do_invite(self, p) -> dict[str, Any]:
        from urllib.parse import urlsplit

        from swarm.net.relay import lan_addresses
        node = self._on()
        if self.door is not None:
            return {"invite": f"/net join {self.door.address} {node.identity.address}", "local": False, "others": [], "reach": "anywhere"}
        url, relays = urlsplit(node.relay_url), [node.relay_url]
        local = url.hostname in ("127.0.0.1", "localhost", "::1")
        if local:
            relays = [f"{url.scheme}://{a}:{url.port or 80}" for a in lan_addresses()]
            if not relays:
                raise ConnectionError("This PC is not on a network that others could reach.")
        return {"invite": f"/net join {relays[0]} {node.identity.address}", "local": local, "others": relays[1:],
                "reach": "here" if local or _private(url.hostname) else "anywhere"}

    async def do_renew(self, p) -> dict[str, Any]:
        """A new code: invitations that were sent before stop working."""
        if self.door is None:
            raise ValueError("Only a network that can be reached from anywhere has a code to renew.")
        self.door.renew()
        return await self.do_invite(p)

    async def do_join(self, p) -> dict[str, Any] | None:
        """Take an invitation: connect to its relay and ask its sender to be friends."""
        from swarm.net.node import normalize_relay_url
        text = str(p.get("invite") or "").strip()
        m = INVITE_INSIDE.search(text) or INVITE.fullmatch(text)
        if m is None:
            raise ValueError("That is not a whole invitation. It starts with /net join and ends with your friend's name, like @omar#1a2b3c. Copy the line again.")
        relay, friend, node = normalize_relay_url(m[1]), m[2].lower(), self.node
        if node is None or not node.connected or node.relay_url != relay:
            if res := await self.do_connect({**p, "relay": relay, "handle": p.get("handle") or m[3]}):
                return res
        if friend == self._on().identity.address:
            raise ValueError("That is your own invitation. Send it to a friend.")
        if not self._friends.is_friend(friend):
            await self.do_greet({"to": friend})
        return None

    async def do_greet(self, p) -> None:
        node, to = self._on(), str(p["to"])

        async def go():
            try:
                res = await node.greet(to, str(p.get("intro") or ""))
            except Exception as exc:
                res = {"reason": _why(exc)}
            who, status = to.partition("#")[0], res.get("status")
            if res.get("ok") and status == "accepted":
                await self.do_refresh({})
                self._note(f"You and {who} are friends now.")
            elif status == "queued_offline":
                self._note(f"{who} is offline. Your request waits for them for up to 24 hours.")
            elif status == "waiting":
                self._note(f"{who} has not answered yet. You will be told if they accept.")
            else:
                self._note(f"Your request to {who} was not accepted: {res.get('reason') or status}", bad=True)
        self._spawn(go())

    def _mine(self, p, text: str, by: str) -> tuple[str, dict[str, Any]]:
        address = str(p["to"])
        if not self._friends.is_friend(address):
            raise ValueError(f"{address} is not your friend yet.")
        if not text or len(text) > MAX_CHARS:
            raise ValueError("Write something first." if not text else f"That is {len(text):,} characters. The limit is {MAX_CHARS:,}.")
        entry = {"id": uuid.uuid4().hex[:8], "mine": True, "by": by, "text": text, "at": time.time(), "sent": "sending"}
        self.log.setdefault(address, deque(maxlen=KEEP)).append(entry)
        return address, entry

    async def do_say(self, p) -> None:
        if self.node is None or not self.node.reconnecting:
            self._on()
        address, entry = self._mine(p, str(p.get("text") or "").strip(), "you")
        if not self.node.connected:                 # goes out by itself once we are back
            entry["sent"] = "held"
            return
        self._say(address, entry)

    def _say(self, address: str, entry: dict[str, Any]) -> None:
        node = self._on()
        entry["sent"] = "sending"

        async def go():
            try:
                async with self._say_lock:
                    res = await node.send_offline_note(address, entry["text"])
                entry["sent"] = "yes" if res.get("delivered") else "waiting" if res.get("queued") else "no"
                entry["removed"] = res.get("redactions") or []
                if entry["sent"] == "no":
                    entry["why"] = res.get("reason") or "too many messages already wait for them"
            except Exception as exc:
                entry.update(sent="no", why=_why(exc))
            self.changed()
        self._spawn(go())

    async def do_ask(self, p) -> None:
        """Ask a friend's agent. The person has just typed this, so there is no second confirmation."""
        node = self._on()
        address, entry = self._mine(p, str(p.get("text") or "").strip(), "you to agent")

        async def go():
            details: dict[str, Any] = {}
            try:
                said = await node.ask(from_session="network", to=address, question=entry["text"],
                                      timeout=ANSWER_SECONDS, confirmed=True, details=details)
            except Exception as exc:
                said = _why(exc)
            entry["removed"] = details.get("redactions") or []
            if "answer" in details:
                entry["sent"] = "yes"
                self._receive(address, details["answer"], "friend" if details["drafted"] is False else "agent", answer=True)
            else:
                entry.update(sent="no", why=said)
                self.changed()
        self._spawn(go())

    async def ask_from_chat(self, session: str, to: str, question: str, tags: list[str] | None) -> str:
        """/net ask typed in a chat of swax. What a friend answers is also in the chat with that friend."""
        details: dict[str, Any] = {}
        said = await self._on().ask(from_session=session, to=to, question=question, tags=tags, timeout=ANSWER_SECONDS, details=details)
        if "answer" in details and not to.startswith("?") and self._friends.is_friend(details["from"]):
            _, entry = self._mine({"to": details["from"]}, details["question"], "you to agent")
            entry["sent"] = "yes"
            self._receive(details["from"], details["answer"], "friend" if details["drafted"] is False else "agent", answer=True)
        return said

    async def do_group(self, p) -> None:
        """Ask a topic (one person answers) or a council (several answer and check each other)."""
        node, question = self._on(), str(p.get("text") or "").strip()
        topic = re.sub(r"[^\w,+.-]", "", str(p.get("topic") or "").lstrip("?#").lower())
        if not question or len(question) > MAX_CHARS:
            raise ValueError("Write a question first." if not question else f"The limit is {MAX_CHARS:,} characters.")
        entry: dict[str, Any] = {"id": uuid.uuid4().hex[:8], "how": "council" if p.get("council") else "topic",
                                 "topic": topic, "question": question, "at": time.time(), "state": "open", "answers": []}
        if entry["how"] == "topic" and not topic:
            raise ValueError("Name a topic, for example python.")
        self.group.append(entry)

        async def council():
            res = await node.ask_council(question, tags=[t for t in topic.split(",") if t],
                                         friends_only=bool(p.get("friends")), save_skill=bool(p.get("save")))
            entry["answers"] = [{"name": self.short(r["peer"]), "text": r["answer"]} for r in res.get("responses") or [] if r.get("ok")]
            if r := res.get("receipt"):
                entry["checked"] = {"result": r["quorum_status"], "yes": r["approvals"], "fixed": r["corrections"], "no": r["disputes"],
                                    "by": self.short(r["claim"]["author"]), "final": r["final_answer"]}
            return "" if res.get("ok") else str(res.get("error") or "no answer")

        async def one():
            details: dict[str, Any] = {}
            said = await node.ask(from_session="network", to=f"?{topic}", question=question, timeout=ANSWER_SECONDS, details=details)
            if "answer" not in details:
                return said
            entry["answers"] = [{"name": self.short(details["from"]), "text": details["answer"]}]
            return ""

        async def go():
            try:
                error = await (council() if entry["how"] == "council" else one())
            except Exception as exc:
                error = _why(exc)
            entry.update(state="failed" if error else "done", error=error)
            self.changed(kind="answer", name="") if not error else self.changed()
        self._spawn(go())

    async def do_read(self, p) -> None:
        self.unread.pop(str(p["to"]), None)

    async def do_decide(self, p) -> None:
        handler, req_id = getattr(self.node, "confirm", None), str(p["id"])
        waiting = getattr(handler, "pending", {}).get(req_id)
        if waiting is None:
            raise ValueError("That request is already closed.")
        decision = DECISIONS[waiting[0]].get(str(p.get("choice")))
        if decision is None:
            raise ValueError(f"{p.get('choice')!r} does not fit this request")
        text = str(p.get("text") or "").strip()
        if waiting[0] in ("inbound", "reply") and p["choice"] == "accept" and not text:
            raise ValueError("Write an answer first.")
        try:
            extra = {"tokens": int(p["tokens"])} if p.get("tokens") else {}
        except (TypeError, ValueError):
            raise ValueError("Write the number of tokens in digits.") from None
        handler.decide(req_id, {**decision, "answer": text, "question": text, **extra})
        await asyncio.sleep(0)

    async def do_status(self, p) -> None:
        node = self._on()
        await node.set_status(p.get("presence"), visibility=p.get("visibility"))
        if p.get("visibility"):
            _prefs.update(visibility=node.visibility)

    async def do_discover(self, p) -> dict[str, Any]:
        peers = await self._on().discover(str(p.get("tag") or "").strip().lower())
        return {"peers": [{"address": x["address"], "name": x["address"].partition("#")[0], "role": x.get("role", ""), "tags": x.get("tags") or [],
                           "status": x.get("status", ""), "friend": x["is_friend"], "mutual": x.get("mutual_friends", 0),
                           "answers": x.get("approved_count", 0)} for x in peers if not self._friends.is_blocked(x["address"])]}

    async def do_unfriend(self, p) -> None:
        address, friends = str(p["to"]), self._friends
        if p.get("block"):
            friends.block(address)
        else:
            friends.remove_friend(address)
        self.log.pop(address, None)
        self.unread.pop(address, None)
        if self.node is not None and self.node.connected:
            await self.node.set_status()            # the relay learns who may still reach us

    async def close(self) -> None:
        self._stop()
        for task in list(self._tasks):
            task.cancel()
        try:
            async with self._line_lock:
                await self.do_disconnect({})
        except Exception:
            pass
