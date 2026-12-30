"""Swax Network Relay (`swax --relay`): routes questions and verified replies between swax nodes.

    swax --relay --host 0.0.0.0 --port 8765

Design properties:
- Challenge-response Ed25519 authentication on connect: a peer's address (`@handle#fp`) is computed
  by the relay directly from the verified public key, so no handle can be spoofed.
- Zero message persistence: the relay holds only live socket references and in-flight request IDs.
- Supports both direct `@handle#fp` / `@handle` routing (end-to-end encrypted) and topic `?tag1,tag2`
  matching with first-claim-wins (`claim` + `withdraw` to other offered peers so no two seniors waste effort).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections import Counter, deque
from collections.abc import Coroutine
from dataclasses import dataclass, field

from swarm.net.identity import (
    ADDRESS,
    clean_remote,
    fingerprint_from_pub,
    hello_bytes,
    normalize_handle,
    verify_encryption_key,
    verify_signature,
)
from swarm.net.ws import MAX_FRAME_BYTES, WebSocket, WebSocketClosed, WSServer, ws_serve
from swarm.within import within

VALID_STATUSES = {"online", "idle-only", "dnd"}
VALID_VISIBILITIES = {"private", "friends-of-friends", "public"}
MAX_TOPIC_OFFERS = 3
RATE_LIMIT_MAX = 120            # max messages per peer per RATE_LIMIT_WINDOW seconds
RATE_LIMIT_WINDOW = 60.0
INBOX_TTL_SECONDS = 86_400.0    # 24h store-and-forward TTL for E2EE offline messages
MAX_INBOX_PER_PEER = 50
MAX_INBOX_PER_SENDER = 10       # so one stranger can't fill somebody's inbox
MAX_INBOXES = 10_000
MAX_NOTE_BYTES = 256 * 1024
MAX_WAITING_BYTES = 64 * 1024 * 1024        # all notes that wait here, in memory
MAX_WAITING_PER_SENDER = 4 * 1024 * 1024
MAX_FRIENDS = 5_000
VERIFY_SECONDS = 1800.0         # a person may have to say yes first
FLOOD = 20                      # so many times the rate limit is no person and no swax: hang up
MAX_ID = 64                     # characters of a request id
MAX_OPEN_PER_PEER = 30          # questions of one person that wait for an answer; the same for friend requests and checks
ASK_TTL = 1800.0                # a node gives up after 15 minutes
IDLE_TIMEOUT = 90.0             # nodes ping every 25s; a silent one is gone
SEND_TIMEOUT = 10.0
MAX_BACKLOG = 8 * 1024 * 1024    # for one peer that doesn't read; then it is dropped
MAX_LIST = 500                  # people in one answer, friends first
CONFIRM_TIMEOUT = 8.0           # for a note to be confirmed; less than a node waits for its answer (15s)
MAX_INBOX_REPLY = MAX_FRAME_BYTES - 64 * 1024


@dataclass
class _Peer:
    address: str
    handle: str
    ed25519_pub: str
    x25519_pub: str
    x25519_sig: str
    ws: WebSocket
    tags: list[str] = field(default_factory=list)
    role: str = "dev"                   # "senior" or "dev"
    bio: str = ""
    status: str = "online"              # online | idle-only | dnd
    visibility: str = "public"          # private | friends-of-friends | public
    model_family: str = ""
    friends: set[str] = field(default_factory=set)
    approved_count: int = 0
    active_claims: int = 0
    rate_times: deque[float] = field(default_factory=deque)
    frames: int = 0                     # in the minute that began at `minute`, pings too
    minute: float = 0.0

    def public_info(self) -> dict:
        return {
            "address": self.address,
            "handle": self.handle,
            "role": self.role,
            "tags": list(self.tags),
            "bio": self.bio,
            "status": self.status,
            "visibility": self.visibility,
            "model_family": self.model_family,
            "ed25519_pub": self.ed25519_pub,
            "x25519_pub": self.x25519_pub,
            "x25519_sig": self.x25519_sig,
            "approved_count": self.approved_count,
        }


@dataclass
class _PendingAsk:
    req_id: str
    asker: str
    direct: bool
    offered_to: set[str] = field(default_factory=set)
    declined_by: set[str] = field(default_factory=set)
    claimed_by: str | None = None
    at: float = field(default_factory=time.monotonic)


class Relay:
    """In-memory WebSocket router for the Swax Network (with visibility, greets, PoPV verify & E2EE offline inbox)."""

    def __init__(self, host: str = "127.0.0.1", port: int = 8765, *, rate_limit: int = RATE_LIMIT_MAX):
        self.host = host
        self.port = port
        self.rate_limit = rate_limit
        self.peers: dict[str, _Peer] = {}
        self.pending: dict[str, _PendingAsk] = {}
        self.pending_verifies: dict[str, tuple[str, str, float]] = {}   # req_id -> (requester, verifier, time)
        self.pending_greets: dict[str, tuple[str, str, float]] = {}   # req_id -> (sender, target, time)
        self.offline_inbox: dict[str, list[dict]] = {}           # recipient_addr -> opaque E2EE/signed items
        self._waiting_bytes: Counter[str] = Counter()            # sender -> how much of theirs waits
        self._swept = 0.0
        self._deliveries: set[asyncio.Task] = set()
        self._server: WSServer | None = None

    @property
    def url(self) -> str:
        if self._server is not None:
            return self._server.url
        connect_host = "127.0.0.1" if self.host in ("0.0.0.0", "::", "") else self.host
        return f"ws://{connect_host}:{self.port}"

    async def start(self) -> Relay:
        self._server = await ws_serve(self._handle_ws, self.host, self.port)
        self.port = self._server.port
        return self

    async def close(self) -> None:
        for task in list(self._deliveries):
            task.cancel()
        for peer in list(self.peers.values()):
            await peer.ws.close()
        self.peers.clear()
        self.pending.clear()
        if self._server is not None:
            await self._server.close()
            self._server = None

    # -------------------------------------------------------- connection ---

    async def _send_safe(self, peer: _Peer, msg: dict) -> bool:
        try:
            await within(peer.ws.send_json(msg), SEND_TIMEOUT)
            return True
        except asyncio.TimeoutError:            # it stopped reading: don't let every next message wait as long
            peer.ws.abort()
            return False
        except Exception:
            return False

    async def _send_confirmed(self, peer: _Peer, msg: dict) -> bool:
        """Send and wait until the peer has read it: a write to a line that is just closing also "works"."""
        if peer.ws.backlog > MAX_BACKLOG:
            peer.ws.abort()
            return False

        async def go() -> bool:
            await peer.ws.send_json(msg)
            return await peer.ws.confirm()
        try:
            return await within(go(), CONFIRM_TIMEOUT)
        except Exception:
            return False

    def _in_background(self, coro: Coroutine) -> None:
        """Waiting for a pong inside a reader would stop that peer's own pongs from being read."""
        task = asyncio.create_task(coro)
        self._deliveries.add(task)
        task.add_done_callback(self._deliveries.discard)

    async def _deliver_note(self, sender: _Peer, to: str, packet: dict, req_id: object) -> None:
        online = self.peers.get(to)
        reason = ""
        if not ADDRESS.fullmatch(to):
            reason = "that is not a full address"
        elif _size(packet) > MAX_NOTE_BYTES:
            reason = f"the message is too long (at most {MAX_NOTE_BYTES // 1024} KB)"
        elif online is not None and sender.address not in online.friends:       # their swax would not show it either
            reason = "you are not in their friends list"
        delivered = not reason and online is not None and await self._send_confirmed(online, packet)
        queued = not reason and not delivered and self._enqueue_offline(to, packet)
        await self._send_safe(sender, {"type": "offline_send_ack", "req_id": req_id, "delivered": delivered, "queued": queued,
                                       "reason": reason or ("" if delivered or queued else "too many messages already wait")})

    async def _deliver_inbox(self, peer: _Peer, req_id: object) -> None:
        waiting = list(self._prune_inbox(peer.address))
        items, size = [], 0
        while waiting:
            size += _size(waiting[0]) + 2
            if items and size > MAX_INBOX_REPLY:
                break
            items.append(waiting.pop(0))
        self._set_inbox(peer.address, waiting)
        reply = {"type": "inbox_items", "req_id": req_id, "items": items, "more": bool(waiting)}
        if not await self._send_confirmed(peer, reply) and items and size <= MAX_INBOX_REPLY:
            self._set_inbox(peer.address, items + self.offline_inbox.get(peer.address, []))

    async def _handle_ws(self, ws: WebSocket) -> None:
        nonce = os.urandom(24).hex()
        await ws.send_json({"type": "challenge", "nonce": nonce})
        try:
            hello = await within(ws.recv_json(), timeout=15.0)
        except Exception:
            await ws.close()
            return
        if hello.get("type") != "hello":
            await ws.send_json({"type": "error", "error": "expected hello"})
            await ws.close()
            return
        try:
            handle = normalize_handle(hello.get("handle", ""))
            ed_pub = str(hello["ed25519_pub"])
            x_pub = str(hello["x25519_pub"])
            x_sig = str(hello["x25519_sig"])
            sig = str(hello["sig"])
        except (KeyError, ValueError) as exc:
            await ws.send_json({"type": "error", "error": f"bad hello: {exc}"})
            await ws.close()
            return
        if not verify_signature(ed_pub, hello_bytes(nonce), sig) or not verify_encryption_key(ed_pub, x_pub, x_sig):
            await ws.send_json({"type": "error", "error": "invalid Ed25519 signature"})
            await ws.close()
            return

        fp = fingerprint_from_pub(ed_pub)
        address = f"@{handle}#{fp}"
        tags = _tags(hello.get("tags"))
        role = "senior" if str(hello.get("role", "")).lower() == "senior" else "dev"
        status = hello.get("status", "online")
        if status not in VALID_STATUSES:
            status = "online"
        visibility = str(hello.get("visibility", "public")).lower()
        if visibility not in VALID_VISIBILITIES:
            visibility = "private"
        model_family = _line(hello.get("model_family"), 48)
        friends = _friends(hello.get("friends"))
        bio = _line(hello.get("bio"), 160)

        old = self.peers.get(address)
        if old is not None and old.ws is not ws:
            # Say why, so the older copy doesn't reconnect and throw this one out in turn.
            await self._send_safe(old, {"type": "replaced"})
            await old.ws.close()
        peer = _Peer(address=address, handle=handle, ed25519_pub=ed_pub, x25519_pub=x_pub, x25519_sig=x_sig,
                     ws=ws, tags=tags, role=role, bio=bio, status=status,
                     visibility=visibility, model_family=model_family, friends=friends)
        self.peers[address] = peer
        queued_count = len(self._prune_inbox(address))
        await self._send_safe(peer, {
            "type": "welcome", "address": address,
            "peers_online": len(self.peers), "inbox_count": queued_count,
        })

        try:
            while True:
                msg = await within(ws.recv_json(), IDLE_TIMEOUT)
                if self._is_flood(peer):
                    ws.abort()
                    break
                await self._dispatch(peer, msg)
        except asyncio.TimeoutError:
            ws.abort()
        except (WebSocketClosed, asyncio.CancelledError, ValueError):
            pass
        finally:
            await self._disconnect(peer)

    async def _disconnect(self, peer: _Peer) -> None:
        if self.peers.get(peer.address) is peer:
            self.peers.pop(peer.address, None)
        for req_id, (asker, verifier, _) in list(self.pending_verifies.items()):
            if peer.address == asker:
                self.pending_verifies.pop(req_id, None)
            elif peer.address == verifier:
                self.pending_verifies.pop(req_id, None)
                if other := self.peers.get(asker):
                    await self._send_safe(other, {"type": "verify_result", "req_id": req_id, "ok": False,
                                                  "status": "unavailable", "reason": f"{verifier} left"})
        # Auto-decline any pending asks offered to or claimed by this disconnected peer
        for req_id, ask in list(self.pending.items()):
            if ask.asker == peer.address:
                for addr in list(ask.offered_to):
                    if other := self.peers.get(addr):
                        await self._send_safe(other, {"type": "withdraw", "req_id": req_id, "reason": "asker_left"})
                self.pending.pop(req_id, None)
                continue
            if peer.address in ask.offered_to:
                await self._handle_decline(peer, req_id, reason="peer_disconnected")

    # ----------------------------------------------------------- routing ---

    def _resolve_direct(self, viewer: _Peer, to: str, *, greeting: bool = False) -> tuple[_Peer | None, str]:
        """Who is private is not told: for others they are the same as somebody who isn't there. A friend request (`greeting`)
        may go to them all the same: it is how one becomes their friend."""
        target = to.strip()[:100]
        nobody = f"{target} is not online, or is private"
        if target in self.peers:
            found = self.peers[target]
            return (found, "") if greeting or self._can_see(viewer, found) else (None, nobody)
        # Allow bare "@handle" if exactly one peer online has that handle
        bare = target.lstrip("@").lower()
        matches = [p for p in self.peers.values() if p.handle == bare]
        seen = [p for p in matches if self._can_see(viewer, p)]
        if len(matches) == 1 and (seen or greeting):
            return matches[0], ""
        if len(seen) == 1 and not greeting:
            return seen[0], ""
        if len(seen) > 1 or (greeting and matches):
            names = ", ".join(p.address for p in seen[:5])
            return None, f"ambiguous handle {target!r}; specify full address" + (f" ({names})" if names else "")
        return None, nobody

    def _can_see(self, viewer: _Peer, target: _Peer) -> bool:
        if viewer.address == target.address:
            return True
        if target.visibility == "public":
            return True
        # Only the target's own list counts: anyone can claim to be somebody's friend.
        if viewer.address in target.friends:
            return True
        if target.visibility == "friends-of-friends":
            # The common friend must confirm it too. While they are away nobody can, and a claim is not enough.
            return any(m in self.peers and viewer.address in self.peers[m].friends
                       for m in viewer.friends & target.friends)
        return False

    def _is_flood(self, peer: _Peer) -> bool:
        now = time.monotonic()
        if now - peer.minute > RATE_LIMIT_WINDOW:
            peer.minute, peer.frames = now, 0
        peer.frames += 1
        return peer.frames > FLOOD * max(self.rate_limit, 1)

    def _ends_a_request(self, peer: _Peer, msg: dict) -> bool:
        """The one answer that an open request asks for. It is counted for who asked: else others could use up this
        person's messages with requests that their swax refuses by itself."""
        mtype, req_id = msg.get("type"), msg.get("req_id")
        if not isinstance(req_id, str):
            return False
        if mtype in ("decline", "reply"):
            ask = self.pending.get(req_id)
            return ask is not None and peer.address in ask.offered_to and peer.address not in ask.declined_by
        if mtype not in ("verify_reply", "greet_reply"):
            return False
        entry = (self.pending_verifies if mtype == "verify_reply" else self.pending_greets).get(req_id)
        return entry is not None and entry[1] == peer.address and (mtype == "verify_reply" or entry[0] == msg.get("to"))

    def _check_rate_limit(self, peer: _Peer) -> bool:
        now = time.time()
        cutoff = now - RATE_LIMIT_WINDOW
        while peer.rate_times and peer.rate_times[0] < cutoff:
            peer.rate_times.popleft()
        if len(peer.rate_times) >= self.rate_limit:
            return False
        peer.rate_times.append(now)
        return True

    def _prune_inbox(self, address: str) -> list[dict]:
        items = self.offline_inbox.get(address) or []
        now = time.time()
        fresh = [it for it in items if now - float(it.get("queued_at", now)) <= INBOX_TTL_SECONDS]
        self._set_inbox(address, fresh[-MAX_INBOX_PER_PEER:])
        return self.offline_inbox.get(address, [])

    def _set_inbox(self, address: str, items: list[dict]) -> None:
        """The only place that changes an inbox, so that the sizes stay right."""
        for sign, some in ((-1, self.offline_inbox.get(address, [])), (1, items)):
            for it in some:
                self._waiting_bytes[str(it.get("from"))] += sign * it["size"]
        for it in self.offline_inbox.get(address, []):
            if self._waiting_bytes[str(it.get("from"))] <= 0:
                del self._waiting_bytes[str(it.get("from"))]
        if items:
            self.offline_inbox[address] = items
        else:
            self.offline_inbox.pop(address, None)

    def _full(self, address: str, size: int) -> bool:
        return (address not in self.offline_inbox and len(self.offline_inbox) >= MAX_INBOXES
                or self._waiting_bytes.total() + size > MAX_WAITING_BYTES)

    def _enqueue_offline(self, recipient: str, packet: dict) -> bool:
        items = self._prune_inbox(recipient)
        size = _size(packet)
        if self._full(recipient, size) and time.monotonic() - self._swept > 60:
            self._swept = time.monotonic()
            for address in list(self.offline_inbox):        # what waits for people who never came back
                self._prune_inbox(address)
        if len(items) >= MAX_INBOX_PER_PEER or size > MAX_NOTE_BYTES or self._full(recipient, size):
            return False
        if self._waiting_bytes[str(packet.get("from"))] + size > MAX_WAITING_PER_SENDER:
            return False
        if sum(it.get("from") == packet.get("from") for it in items) >= MAX_INBOX_PER_SENDER:
            return False
        self._set_inbox(recipient, [*items, {**packet, "queued_at": time.time(), "size": size}])
        return True

    def _match_topic_peers(self, asker_addr: str, tags: list[str]) -> list[_Peer]:
        asker = self.peers.get(asker_addr)
        wanted = {t.strip().lower() for t in tags if t.strip() and t.strip().lower() != "any"}
        candidates = []
        for p in self.peers.values():
            if p.address == asker_addr or p.status == "dnd":
                continue
            if asker is not None and not self._can_see(asker, p):
                continue
            overlap = len(wanted & set(p.tags)) if wanted else 1
            if wanted and overlap == 0 and "general" not in p.tags and "any" not in p.tags:
                continue
            # Rank: highest tag overlap, senior role first, fewest active claims
            candidates.append((overlap, 1 if p.role == "senior" else 0, -p.active_claims, p.approved_count, p))
        candidates.sort(key=lambda row: row[:4], reverse=True)
        return [row[4] for row in candidates[:MAX_TOPIC_OFFERS]]

    async def _dispatch(self, peer: _Peer, msg: dict) -> None:
        mtype = msg.get("type")
        if mtype == "ping":
            await self._send_safe(peer, {"type": "pong"})
            return
        if self._ends_a_request(peer, msg):
            peer.frames -= 1
        elif not self._check_rate_limit(peer):
            await self._send_safe(peer, {"type": "error", "req_id": msg.get("req_id"),
                                         "error": "rate_limited: too many messages"})
            return
        rid = msg.get("req_id")
        if rid is not None and not (isinstance(rid, str) and len(rid) <= MAX_ID):
            await self._send_safe(peer, {"type": "error", "error": "a request id is a text of at most 64 characters"})
            return
        if mtype in ("list_peers", "discover"):
            tag = str(msg.get("tag", "")).strip().lower()
            only_others = mtype == "discover"
            peers = []
            for p in sorted(self.peers.values(), key=lambda p: p.address not in peer.friends):
                if only_others and p.address == peer.address:
                    continue
                if not self._can_see(peer, p):
                    continue
                if tag and tag not in p.tags and "any" not in p.tags:
                    continue
                info = p.public_info()
                info["is_friend"] = p.address in peer.friends
                info["mutual_friends"] = len(peer.friends & p.friends)
                peers.append(info)
                if len(peers) >= MAX_LIST:
                    break
            await self._send_safe(peer, {"type": "peers", "req_id": msg.get("req_id"), "peers": peers})
            return
        if mtype == "lookup_peer":
            target, err = self._resolve_direct(peer, str(msg.get("to", "")))
            await self._send_safe(peer, {
                "type": "peer_info",
                "req_id": msg.get("req_id"),
                "peer": target.public_info() if target else None,
                "error": err or None,
            })
            return
        if mtype == "status":
            if msg.get("status") in VALID_STATUSES:
                peer.status = msg["status"]
            if "tags" in msg and isinstance(msg["tags"], list):
                peer.tags = _tags(msg["tags"])
            if "bio" in msg:
                peer.bio = _line(msg["bio"], 160)
            if "role" in msg:
                peer.role = "senior" if str(msg["role"]).lower() == "senior" else "dev"
            if msg.get("visibility") in VALID_VISIBILITIES:
                peer.visibility = str(msg["visibility"])
            if "model_family" in msg:
                peer.model_family = _line(msg["model_family"], 48)
            if "friends" in msg and isinstance(msg["friends"], list):
                peer.friends = _friends(msg["friends"])
            await self._send_safe(peer, {"type": "status_ack", "req_id": msg.get("req_id"),
                                         "peer": peer.public_info()})
            return
        if mtype == "direct":           # sealed friend-to-friend data; the relay can't tell what it is
            target = self.peers.get(str(msg.get("to", "")))
            sent = target is not None and peer.address in target.friends and await self._send_safe(target, {
                "type": "incoming_direct", "from": peer.address, "msg_id": msg.get("msg_id"),
                "timestamp": msg.get("timestamp"), "envelope": msg.get("envelope"), "sig": msg.get("sig"),
            })
            await self._send_safe(peer, {"type": "direct_ack", "req_id": msg.get("req_id"), "ok": bool(sent)})
            return
        if mtype == "greet":
            await self._handle_greet(peer, msg)
            return
        if mtype == "greet_reply":
            await self._handle_greet_reply(peer, msg)
            return
        if mtype == "verify_req":
            await self._handle_verify_req(peer, msg)
            return
        if mtype == "verify_reply":
            await self._handle_verify_reply(peer, msg)
            return
        if mtype == "offline_send":
            target_addr = str(msg.get("to", "")).strip()
            packet = {
                "type": "offline_message",
                "msg_id": str(msg.get("msg_id") or os.urandom(8).hex())[:MAX_ID],
                "from": peer.address,
                "from_ed25519_pub": peer.ed25519_pub,
                "from_x25519_pub": peer.x25519_pub,
                "from_x25519_sig": peer.x25519_sig,
                "kind": str(msg.get("kind", "note"))[:20],
                "envelope": msg.get("envelope"),
                "sig": msg.get("sig"),
            }
            self._in_background(self._deliver_note(peer, target_addr, packet, msg.get("req_id")))
            return
        if mtype == "fetch_inbox":
            self._in_background(self._deliver_inbox(peer, msg.get("req_id")))
            return
        if mtype == "ask":
            await self._handle_ask(peer, msg)
            return
        if mtype == "claim":
            await self._handle_claim(peer, str(msg.get("req_id", "")))
            return
        if mtype == "decline":
            await self._handle_decline(peer, str(msg.get("req_id", "")), reason=str(msg.get("reason", "declined")))
            return
        if mtype == "reply":
            await self._handle_reply(peer, msg)
            return
        if mtype == "cancel_ask":
            await self._handle_cancel(peer, str(msg.get("req_id", "")))
            return

    async def _handle_greet(self, sender: _Peer, msg: dict) -> None:
        req_id = str(msg.get("req_id", ""))
        to = str(msg.get("to", "")).strip()
        target, err = self._resolve_direct(sender, to, greeting=True)
        packet = {
            "type": "incoming_greet",
            "req_id": req_id,
            "from": sender.address,
            "from_handle": sender.handle,
            "from_role": sender.role,
            "from_tags": list(sender.tags),
            "from_bio": sender.bio,
            "from_model_family": sender.model_family,
            "from_ed25519_pub": sender.ed25519_pub,
            "from_x25519_pub": sender.x25519_pub,
            "from_x25519_sig": sender.x25519_sig,
            "intro": str(msg.get("intro", ""))[:240],
            "timestamp": msg.get("timestamp"),
            "nonce": msg.get("nonce"),
            "sig": msg.get("sig"),
        }
        now = time.time()
        self.pending_greets = {k: v for k, v in self.pending_greets.items() if now - v[2] <= INBOX_TTL_SECONDS}
        if (target is not None or ADDRESS.fullmatch(to)) and sum(v[0] == sender.address for v in self.pending_greets.values()) >= 3 * MAX_OPEN_PER_PEER:
            await self._send_safe(sender, {"type": "greet_result", "req_id": req_id, "ok": False, "status": "unavailable",
                                           "reason": "too many of your friend requests wait for an answer"})
            return
        if req_id and req_id not in self.pending_greets and (target is not None or ADDRESS.fullmatch(to)):
            self.pending_greets[req_id] = (sender.address, target.address if target else to, now)
        if target is None:
            # If full address @handle#fp was given, queue it in their offline inbox!
            if ADDRESS.fullmatch(to):
                queued = self._enqueue_offline(to, packet)
                await self._send_safe(sender, {"type": "greet_result", "req_id": req_id,
                                               "ok": queued, "status": "queued_offline" if queued else "inbox_full",
                                               "to": to})
                return
            await self._send_safe(sender, {"type": "greet_result", "req_id": req_id,
                                           "ok": False, "status": "unavailable", "reason": err})
            return
        if target.address == sender.address:
            await self._send_safe(sender, {"type": "greet_result", "req_id": req_id,
                                           "ok": False, "status": "bad_request", "reason": "cannot greet yourself"})
            return
        await self._send_safe(target, packet)

    async def _handle_greet_reply(self, responder: _Peer, msg: dict) -> None:
        req_id = str(msg.get("req_id", ""))
        to_addr = str(msg.get("to", "")).strip()
        accepted = bool(msg.get("accepted"))
        entry = self.pending_greets.get(req_id)
        if entry is None or entry[:2] != (to_addr, responder.address):
            return                                  # an answer to a request nobody made
        self.pending_greets.pop(req_id, None)
        if accepted and to_addr:
            responder.friends.add(to_addr)
            if other := self.peers.get(to_addr):
                other.friends.add(responder.address)
        result_pkt = {
            "type": "greet_result",
            "req_id": req_id,
            "ok": accepted,
            "status": "accepted" if accepted else "declined",
            "from": responder.address,
            "from_handle": responder.handle,
            "from_role": responder.role,
            "from_tags": list(responder.tags),
            "from_model_family": responder.model_family,
            "from_ed25519_pub": responder.ed25519_pub,
            "from_x25519_pub": responder.x25519_pub,
            "from_x25519_sig": responder.x25519_sig,
            "note": str(msg.get("note", ""))[:200],
            "timestamp": msg.get("timestamp"),
            "nonce": msg.get("nonce"),
            "sig": msg.get("sig"),
        }
        if other := self.peers.get(to_addr):
            await self._send_safe(other, result_pkt)
        elif accepted and "#" in to_addr:
            self._enqueue_offline(to_addr, result_pkt)

    async def _handle_verify_req(self, requester: _Peer, msg: dict) -> None:
        req_id = str(msg.get("req_id", ""))
        to = str(msg.get("to", "")).strip()
        target, err = self._resolve_direct(requester, to)
        if target is None:
            await self._send_safe(requester, {"type": "verify_result", "req_id": req_id,
                                              "ok": False, "status": "unavailable", "reason": err})
            return
        if target.address == requester.address:
            await self._send_safe(requester, {"type": "verify_result", "req_id": req_id,
                                              "ok": False, "status": "bad_request", "reason": "cannot self-verify"})
            return
        now = time.monotonic()
        self.pending_verifies = {k: v for k, v in self.pending_verifies.items() if now - v[2] < VERIFY_SECONDS}
        if not req_id or req_id in self.pending_verifies:
            await self._send_safe(requester, {"type": "verify_result", "req_id": req_id, "ok": False,
                                              "status": "bad_request", "reason": "request id already in use"})
            return
        if sum(v[0] == requester.address for v in self.pending_verifies.values()) >= MAX_OPEN_PER_PEER:
            await self._send_safe(requester, {"type": "verify_result", "req_id": req_id, "ok": False,
                                              "status": "bad_request", "reason": "too many of your requests wait for an answer"})
            return
        self.pending_verifies[req_id] = (requester.address, target.address, now)
        await self._send_safe(target, {
            "type": "incoming_verify",
            "req_id": req_id,
            "from": requester.address,
            "from_ed25519_pub": requester.ed25519_pub,
            "from_x25519_pub": requester.x25519_pub,
            "from_x25519_sig": requester.x25519_sig,
            "envelope": msg.get("envelope"),
            "timestamp": msg.get("timestamp"),
            "nonce": msg.get("nonce"),
            "sig": msg.get("sig"),
        })

    async def _handle_verify_reply(self, verifier: _Peer, msg: dict) -> None:
        req_id = str(msg.get("req_id", ""))
        entry = self.pending_verifies.get(req_id)
        if entry is None or verifier.address != entry[1]:
            return
        requester_addr = entry[0]
        self.pending_verifies.pop(req_id, None)
        if requester := self.peers.get(requester_addr):
            await self._send_safe(requester, {
                "type": "verify_result",
                "req_id": req_id,
                "ok": bool(msg.get("ok", True)),
                "status": _line(msg.get("status", "attested"), 40),
                "from": verifier.address,
                "from_ed25519_pub": verifier.ed25519_pub,
                "from_x25519_pub": verifier.x25519_pub,
                "from_x25519_sig": verifier.x25519_sig,
                "envelope": msg.get("envelope"),
                "reason": _line(msg.get("reason"), 200),
                "sig": msg.get("sig"),
            })

    async def _handle_ask(self, asker: _Peer, msg: dict) -> None:
        req_id = str(msg.get("req_id", ""))
        to = str(msg.get("to", "")).strip()
        raw = msg.get("tags")           # they are signed as they are, so too many or too long ones are refused, not cut
        if raw is not None and _size({"t": raw}) > 4096:
            raw = to = ""
        tags = [str(t).strip().lower() for t in (raw if isinstance(raw, list) else []) if str(t).strip()]
        if not req_id or not to:
            await self._send_safe(asker, {"type": "ask_result", "req_id": req_id, "ok": False,
                                          "status": "bad_request", "reason": "missing req_id or to"})
            return
        if req_id in self.pending:
            await self._send_safe(asker, {"type": "ask_result", "req_id": req_id, "ok": False,
                                          "status": "bad_request", "reason": "request id already in use"})
            return
        self._forget_old_asks()
        if sum(a.asker == asker.address for a in self.pending.values()) >= MAX_OPEN_PER_PEER:
            await self._send_safe(asker, {"type": "ask_result", "req_id": req_id, "ok": False,
                                          "status": "bad_request", "reason": "too many of your questions wait for an answer"})
            return

        direct = to.startswith("@")
        if direct:
            target, err = self._resolve_direct(asker, to)
            if target is None:
                await self._send_safe(asker, {"type": "ask_result", "req_id": req_id, "ok": False,
                                              "status": "unavailable", "reason": err})
                return
            if target.address == asker.address:
                await self._send_safe(asker, {"type": "ask_result", "req_id": req_id, "ok": False,
                                              "status": "bad_request", "reason": "cannot ask yourself"})
                return
            if target.status == "dnd":
                await self._send_safe(asker, {"type": "ask_result", "req_id": req_id, "ok": False,
                                              "status": "unavailable", "reason": f"{target.address} is in DND mode"})
                return
            targets = [target]
        else:
            query_tags = list(tags)
            if to.startswith("?"):
                for t in to[1:].split(","):
                    t = t.strip().lower()
                    if t and t not in query_tags:
                        query_tags.append(t)
            targets = self._match_topic_peers(asker.address, query_tags)
            if not targets:
                await self._send_safe(asker, {
                    "type": "ask_result", "req_id": req_id, "ok": False, "status": "no_peers",
                    "reason": f"No online mentors match tags ({', '.join(query_tags) or 'any'}).",
                })
                return

        ask = _PendingAsk(req_id=req_id, asker=asker.address, direct=direct,
                          offered_to={p.address for p in targets})
        self.pending[req_id] = ask
        packet = {
            "type": "incoming_ask",
            "req_id": req_id,
            "to": to,
            "direct": direct,
            "from": asker.address,
            "from_role": asker.role,
            "from_bio": asker.bio,
            "from_ed25519_pub": asker.ed25519_pub,
            "from_x25519_pub": asker.x25519_pub,
            "from_x25519_sig": asker.x25519_sig,
            "tags": tags,
            "envelope": msg.get("envelope"),          # present for direct E2EE asks
            "question": msg.get("question"),          # present for topic broadcast asks
            "sig": msg.get("sig"),
        }
        for target in targets:
            await self._send_safe(target, packet)

    def _forget_old_asks(self) -> None:
        now = time.monotonic()
        for req_id in [k for k, a in self.pending.items() if now - a.at > ASK_TTL]:
            ask = self.pending.pop(req_id)
            if ask.claimed_by and (claimer := self.peers.get(ask.claimed_by)):
                claimer.active_claims = max(0, claimer.active_claims - 1)

    async def _handle_claim(self, peer: _Peer, req_id: str) -> None:
        ask = self.pending.get(req_id)
        if ask is None or peer.address not in ask.offered_to:
            await self._send_safe(peer, {"type": "claimed", "req_id": req_id, "ok": False, "reason": "expired"})
            return
        if ask.claimed_by is not None and ask.claimed_by != peer.address:
            await self._send_safe(peer, {"type": "claimed", "req_id": req_id, "ok": False, "reason": "already_claimed"})
            return
        if ask.claimed_by is None:
            ask.claimed_by = peer.address
            peer.active_claims += 1
        await self._send_safe(peer, {"type": "claimed", "req_id": req_id, "ok": True})
        # Withdraw offer from any other mentors so they don't duplicate work
        for other_addr in list(ask.offered_to):
            if other_addr != peer.address:
                if other := self.peers.get(other_addr):
                    await self._send_safe(other, {"type": "withdraw", "req_id": req_id, "reason": "claimed_by_other"})

    async def _handle_decline(self, peer: _Peer, req_id: str, reason: str = "declined") -> None:
        ask = self.pending.get(req_id)
        if ask is None or peer.address not in ask.offered_to:
            return
        reason = _line(reason, 200)
        ask.declined_by.add(peer.address)
        if ask.claimed_by == peer.address:
            ask.claimed_by = None
            peer.active_claims = max(0, peer.active_claims - 1)
            # If the claimer backed out at Gate 3, notify the asker immediately
            self.pending.pop(req_id, None)
            if asker := self.peers.get(ask.asker):
                await self._send_safe(asker, {"type": "ask_result", "req_id": req_id, "ok": False,
                                              "status": "declined", "reason": f"{peer.address} cancelled ({reason})"})
            return
        if ask.claimed_by is None and ask.offered_to <= ask.declined_by:
            self.pending.pop(req_id, None)
            if asker := self.peers.get(ask.asker):
                await self._send_safe(asker, {"type": "ask_result", "req_id": req_id, "ok": False,
                                              "status": "declined", "reason": "Declined by available developers"})

    async def _handle_reply(self, peer: _Peer, msg: dict) -> None:
        req_id = str(msg.get("req_id", ""))
        ask = self.pending.get(req_id)
        if (ask is None or peer.address not in ask.offered_to
                or (ask.claimed_by is not None and ask.claimed_by != peer.address)):
            await self._send_safe(peer, {"type": "reply_ack", "req_id": req_id, "ok": False,
                                         "reason": "the question expired or the asker left"})
            return
        if ask.claimed_by == peer.address:
            peer.active_claims = max(0, peer.active_claims - 1)
        peer.approved_count += 1
        self.pending.pop(req_id, None)
        delivered = False
        if asker := self.peers.get(ask.asker):
            delivered = await self._send_safe(asker, {
                "type": "ask_result",
                "req_id": req_id,
                "ok": True,
                "status": "answered",
                "from": peer.address,
                "from_role": peer.role,
                "from_tags": list(peer.tags),
                "from_bio": peer.bio,
                "from_ed25519_pub": peer.ed25519_pub,
                "from_x25519_pub": peer.x25519_pub,
                "from_x25519_sig": peer.x25519_sig,
                "envelope": msg.get("envelope"),
                "sig": msg.get("sig"),
            })
        await self._send_safe(peer, {"type": "reply_ack", "req_id": req_id, "ok": delivered,
                                     "reason": "" if delivered else "the asker left"})

    async def _handle_cancel(self, asker: _Peer, req_id: str) -> None:
        ask = self.pending.get(req_id)
        if ask is None or ask.asker != asker.address:
            return
        self.pending.pop(req_id, None)
        for addr in list(ask.offered_to):
            if other := self.peers.get(addr):
                if ask.claimed_by == addr:
                    other.active_claims = max(0, other.active_claims - 1)
                await self._send_safe(other, {"type": "withdraw", "req_id": req_id, "reason": "asker_cancelled"})


def _size(packet: dict) -> int:
    return len(json.dumps(packet, ensure_ascii=False).encode("utf-8", "replace"))


def _line(text: object, most: int) -> str:
    """What a person says about themselves: one line, safe to print."""
    return " ".join(clean_remote(text).split())[:most]


def _tags(raw: object) -> list[str]:
    return [t for t in (_line(x, 32).lower() for x in (raw if isinstance(raw, list) else [])[:50]) if t][:12]


def _friends(raw: object) -> set[str]:
    return {a.strip() for a in (raw if isinstance(raw, list) else [])[:MAX_FRIENDS] if isinstance(a, str) and a.strip()}


def lan_addresses() -> list[str]:
    """This PC's private IPv4 addresses, for the "connect from another PC" hint."""
    import ipaddress
    import socket
    try:
        found = {info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)}
    except OSError:
        found = set()
    main = ""
    try:                                    # the address of the real network, not of a VPN or a virtual machine
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("10.255.255.255", 1))        # UDP: this only picks a route, nothing is sent
            main = probe.getsockname()[0]
            found.add(main)
    except OSError:
        pass
    return sorted((a for a in found if not ipaddress.ip_address(a).is_loopback), key=lambda a: (a != main, a))


async def serve_forever(host: str = "0.0.0.0", port: int = 8765) -> int:
    relay = Relay(host=host, port=port)
    await relay.start()
    print(f"Swax Network Relay listening on {relay.url}  (bind {host}:{relay.port})", flush=True)
    if host in ("0.0.0.0", "::", ""):
        for addr in lan_addresses():
            print(f"  PCs on the same network:  /net on <name> --relay ws://{addr}:{relay.port}", flush=True)
        print("  PCs on other networks:    this relay needs a public address (a server, a tunnel, or a\n"
              "                            forwarded port). Use wss:// there. See /net --describe.", flush=True)
    try:
        await asyncio.Future()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await relay.close()
    return 0


def main(host: str = "0.0.0.0", port: int = 8765) -> int:
    try:
        return asyncio.run(serve_forever(host, port))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"swax --relay: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
