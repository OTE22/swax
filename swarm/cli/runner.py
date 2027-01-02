"""Runner: the terminal as one client of a headless Hub.

The input line (prompt_toolkit) owns the main thread. The Hub and its sessions run
on an asyncio loop in a daemon thread. That loop stays up for the whole session,
so MCP servers stay connected between turns.

    main thread                              loop thread
    -----------                              -----------
    runner.send("prompt" | "steer" | ...) ──▶ MessageBus ──▶ Session "main" ──▶ Harness
                                          ◀── EventBus  ◀── events → gui panels
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time

from pathlib import Path
from typing import Any

from swarm.cli import gui as ui
from swarm.context import scratch
from swarm.hub import Hub, SessionBusy, TurnEnded
from swarm.security.permissions import PermissionPolicy
from swarm.security.sandbox import Sandbox
from swarm.tools import ask
from swarm.tools.toolbox import Toolbox

SESSION = "main"


class Runner:
    name = SESSION                                        # the session the person talks to
    screen = True                                         # a terminal; an editor's chat draws for itself
    waiting: tuple[str, ...] = ()                         # messages an editor keeps back until the turn is over

    def __init__(self, model: str, swarm: bool = False, *, sandbox_mode: str = "auto",
                 permission_mode: str = "default", guardrail_profile: str = "standard",
                 agent: str = "", team_name: str = "", delegate_mode: bool = False,
                 session_name_label: str = ""):
        from swarm import paths as _paths
        from swarm.checkpoints import CheckpointManager
        from swarm.cli.chat import Chat
        from swarm.cli.questions import PERMISSION_SECONDS, Questions
        from swarm.evals.replay import ReplayRecorder
        from swarm.security.guardrails import GuardrailEngine
        from swarm.net.prefs import WindowLock
        from swarm.security.permissions import QueuePermissionPrompter
        from swarm.sessions import SessionStore

        _paths.ensure_home_dirs()
        self.swarm = swarm
        self.verbose = False
        self.totals = {
            "prompt": 0, "completion": 0, "reasoning": 0, "cached": 0, "calls": 0,
            "cost_usd": 0.0, "cache_saved_usd": 0.0, "unpriced": 0,
        }
        self._calls: dict[str, tuple[int, int]] = {}      # tool_call_id -> (index, total) of this step
        self._tool: tuple[str, int, int, float] | None = None
        self.active: str | None = None                    # the in_progress todo, for the status line
        self._future = None
        self.sessions = SessionStore()
        self.session_id: str | None = None
        self.saved_at = time.monotonic()
        self.checkpoints = CheckpointManager(Path.cwd())
        self.web_cockpit: Any = None
        self.opik_tracer: Any = None
        self.chat = Chat(self)
        self.questions = Questions(lambda: bool(self.chat.name))
        self.relay: Any = None                            # a relay run by this window (/net host)
        self.door: Any = None                             # lets friends from other networks in to it (/net host anywhere)
        self._say_lock = asyncio.Lock()                   # chat messages leave in the order they were typed
        self._net_lock = WindowLock()
        self._tasks: set[asyncio.Task] = set()

        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop_main, daemon=True, name="agent-loop").start()
        self.hub = Hub()
        self.sandbox = Sandbox(mode=sandbox_mode, workspace_root=Path.cwd(), lazy=True)  # type: ignore[arg-type]
        self.permissions = PermissionPolicy(
            mode=permission_mode, root=Path.cwd(),        # type: ignore[arg-type]
            prompter=QueuePermissionPrompter(self.hub, PERMISSION_SECONDS if ui.INTERACTIVE else 180.0),
        )
        self.hub.channels.main = self.name
        self.hub.channels.bind_permission_decider(self._channel_perm_decide)
        self.guardrails = GuardrailEngine(profile=guardrail_profile, root=Path.cwd())  # type: ignore[arg-type]
        self.recorder = ReplayRecorder(self.hub, session_name=self.name)
        self.hub.events.subscribe(self.on_event)               # main: full panels; helpers: one line each
        toolbox = Toolbox(mcp_config=Path.cwd() / ".agent" / "mcp.json")
        if ui.INTERACTIVE:                                     # nobody sits in front of a pipe
            toolbox.add_toolset("ask", ask.toolset(self.questions.ask_user), [ask.TOOL])
        self.session = self.call(self.hub.spawn(
            self.name, model, coordinator=(swarm or bool(team_name)), agent=agent, sandbox=self.sandbox, toolbox=toolbox,
            permissions=self.permissions, guardrails=self.guardrails))
        self.harness = self.session.harness                # read-only use: history, toolbox, model name
        self.ce = self.harness.ce
        if team_name:
            self.hub.team.create(team_name, lead=self.name, delegate_mode=delegate_mode)
        try:
            self.call(self.hub.enable_cross_session(
                session_name=self.name, name=session_name_label, root=self.harness.workspace.root,
            ), timeout=5)
        except Exception:
            pass

    def rename_session(self, new_name: str) -> str:
        bridge = getattr(self.hub, "cross_session", None)
        if bridge is None:
            raise RuntimeError("Cross-session messaging bridge is not running.")
        return bridge.rename(new_name)

    def _loop_main(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    # ---------------------------------------------------------------- control

    def call(self, coro, timeout: float | None = None):
        """Run a coroutine on the agent loop and wait for its result."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def team(self) -> list:
        """This session and its helpers, itself first."""
        return list(self.hub.sessions.values())

    @property
    def busy(self) -> bool:
        """Is this session in a turn? A helper, a teammate or a channel can start one too, not only this terminal."""
        if self._future is not None and not self._future.done():
            return True
        return bool(getattr(getattr(self, "session", None), "busy", False))

    def send(self, kind: str, text: str = "", timeout: float | None = 30):
        """A command to the session through the message bus; waits for its result."""
        return self.hub.send(self.name, kind, text).result(timeout)

    def start(self, prompt: str) -> None:
        """Run a turn in the background; the input line stays open."""
        self._begin(prompt)
        self._future.add_done_callback(self._show_failure)

    def _begin(self, prompt: str) -> None:
        self.checkpoints.create_soon(self.harness, label=prompt[:60])
        self._future = self.hub.send(self.name, "prompt", prompt)

    def run(self, prompt: str) -> None:
        """Run a turn and wait for it (piped input)."""
        self._begin(prompt)
        concurrent.futures.wait([self._future])
        self._show_failure(self._future)
        self.wait(1)                                      # the last lines of the turn

    @staticmethod
    def _show_failure(future) -> None:
        """The harness shows what goes wrong inside a turn. This is a turn that never ran, or a bug: say so too."""
        if future.cancelled():
            return
        exc = future.exception()
        if isinstance(exc, SessionBusy):
            ui.error(f"This was not started: {exc}.")
        elif exc is not None and not isinstance(exc, TurnEnded):
            ui.error(f"The turn failed: {type(exc).__name__}: {exc}")

    def wait(self, timeout: float = 5) -> None:
        """Until the session is idle, whoever started its turn."""
        end = time.monotonic() + timeout
        while self.busy and time.monotonic() < end:
            time.sleep(0.01)

    def close(self) -> None:
        if getattr(self, "opik_tracer", None) is not None:
            try:
                if lost := self.opik_tracer.stop():
                    ui.warn(f"Opik didn't get {lost} record(s) of this session.")
            except Exception:
                pass
            self.opik_tracer = None
        if getattr(self, "recorder", None) is not None:
            try:
                self.recorder.close()
            except Exception:
                pass
        if self.web_cockpit is not None:
            try:
                self.call(self.web_cockpit.close(), timeout=5)
            except Exception:
                pass
            self.web_cockpit = None
        try:
            self.call(self.hub.close(), timeout=15)
        except Exception:
            pass
        self.net_host_stop()
        self._net_lock.release()
        self.loop.call_soon_threadsafe(self.loop.stop)

    def start_web(self, host: str = "127.0.0.1", port: int = 8787) -> str:
        from swarm.cli.web import WebCockpit
        if self.web_cockpit is not None:
            return self.web_cockpit.link
        wc = WebCockpit(self.hub, host=host, port=port, sandbox=self.sandbox, permissions=self.permissions, main=self.name)
        self.call(wc.start(), timeout=10)
        self.web_cockpit = wc
        return wc.link

    def stop_web(self) -> bool:
        if self.web_cockpit is None:
            return False
        self.call(self.web_cockpit.close(), timeout=5)
        self.web_cockpit = None
        return True

    def opik_start(self, url: str | None = None, project: str | None = None) -> dict:
        from swarm.evals.opik_bridge import OpikClient, OpikTracer
        client, ping = OpikClient.auto_detect(url, project)
        if not ping.get("ok"):
            return ping                         # the one that runs goes on
        if self.opik_tracer is not None:
            self.opik_tracer.stop()
            self.opik_tracer = None
        tracer = OpikTracer(self.hub, client, session_name=self.name)
        tracer.start()
        self.opik_tracer = tracer
        return {**ping, "tracing": True}

    def opik_stop(self) -> bool:
        if self.opik_tracer is None:
            return False
        self.opik_tracer.stop()
        self.opik_tracer = None
        return True

    # ----------------------------------------------------------------- events

    def spawn(self, name: str, model: str | None = None, worktree: bool = False, *, agent: str = ""):
        root = self.session.workspace.root
        return self.call(self.hub.spawn(name, model or self.harness.model, root=root, worktree=worktree,
                                        agent=agent, parent=self.name, sandbox=self.sandbox,
                                        permissions=self.permissions,
                                        guardrails=self.guardrails.clone_for_child(),
                                        budget_controller=self.harness.budget), timeout=120)

    def send_to(self, name: str, kind: str, text: str = ""):
        """A command to any session. A prompt returns at once; its progress shows as helper lines."""
        future = self.hub.send(name, kind, text, sender="user")
        return future if kind == "prompt" else future.result(30)

    def run_swarm(self, tasks: list[dict], *, worktree: bool = False, model: str | None = None,
                  auto_close: bool = True, timeout_seconds: int = 600) -> list[dict]:
        return self.call(
            self.hub.run_swarm(
                tasks, parent=self.name, default_model=model or self.harness.model,
                worktree=worktree, auto_close=auto_close, timeout_seconds=timeout_seconds,
            ),
            timeout=timeout_seconds + 30,
        )

    def diff_agent(self, name: str) -> dict:
        from swarm.hub import diff_worktree
        return diff_worktree(self.session.workspace.root, name)

    def merge_agent(self, name: str, *, squash: bool = False, cleanup: bool = True,
                    commit_message: str = "") -> dict:
        from swarm.hub import merge_worktree

        def close() -> None:
            if name in self.hub.sessions and name != self.name:
                self.send_to(name, "close")

        return merge_worktree(
            self.session.workspace.root, name,
            squash=squash, cleanup=cleanup, commit_message=commit_message, ready=close,
        )

    # --------------------------------------------------------- Swax Network

    @property
    def network(self):
        return self.hub.network

    def net_connect(self, handle: str, *, relay_url: str | None = None, tags: list[str] | None = None,
                    role: str = "dev", bio: str = "", status: str = "online",
                    visibility: str = "private", remember: bool = False,
                    keep_trying: bool = False) -> dict:
        from swarm.cli.questions import NETWORK_SECONDS
        from swarm.net import prefs
        from swarm.net.identity import Identity
        from swarm.net.node import QueueConfirmHandler, SwaxNode

        if self.hub.network is not None:            # also stops one that is still reconnecting
            self.call(self.hub.network.disconnect(), timeout=10)
        ident = Identity.load_or_create(handle)
        confirm = QueueConfirmHandler(self.hub, NETWORK_SECONDS if ui.INTERACTIVE else 180.0)
        node = SwaxNode(self.hub, ident, relay_url=relay_url, tags=tags, role=role,
                        bio=bio, status=status, visibility=visibility, confirm=confirm)  # type: ignore[arg-type]
        self._net_lock.acquire()
        if keep_trying:
            self.call(node.connect_or_keep_trying(), timeout=25)
            return node._info()
        info = self.call(node.connect(), timeout=20)
        if remember:
            prefs.update(handle=ident.handle, relay=node.relay_url, tags=node.tags, role=node.role,
                         visibility=node.visibility, auto=True)
        return info

    def net_autostart(self):
        """Join the network the way it was joined last time, in the background. Returns the thread, if any."""
        from swarm.net import prefs
        from swarm.net.iroh_line import relay_name

        saved = prefs.load()
        wants_net = saved.auto and saved.handle
        if not wants_net and not saved.host_port:
            return None
        if not self._net_lock.acquire():
            ui.info("Another swax window is on the Swax Network, so this one stays offline. /net on moves it here.")
            return None

        def go():
            if saved.host_port:
                try:
                    self.net_host(saved.host_port, saved.host_anywhere)
                    ui.info("Your network is open for friends anywhere who have your invitation. /net host off stops it." if saved.host_anywhere else
                            f"Your relay is running on port {saved.host_port}, for people on your network. /net host off stops it.")
                except Exception as exc:
                    ui.warn(f"Your relay didn't start: {exc}")
            if wants_net:
                try:
                    self.net_connect(saved.handle, relay_url=saved.relay or None, tags=saved.tags, role=saved.role,
                                     visibility=saved.visibility, keep_trying=True)
                    if not self.network.connected:
                        ui.info(f"No answer yet from {relay_name(self.network.relay_url)}. Swax keeps trying. /net off stops that.")
                except Exception as exc:
                    ui.warn(f"Could not join the Swax Network: {exc}. Type /net on to try again.")
        thread = threading.Thread(target=go, daemon=True, name="net-autostart")
        thread.start()
        return thread

    def net_host(self, port: int = 8765, anywhere: bool = False) -> int:
        """Run a relay in this window. Returns its port. `anywhere`: friends in other networks reach it too, over iroh and with
        the code of the invitation. The port itself, which has no password, is then only for this PC."""
        from swarm.net.iroh_line import Door
        from swarm.net.relay import Relay

        if self.relay is not None and anywhere != (self.door is not None):
            self.net_host_stop()
        if self.relay is None:
            relay = Relay("127.0.0.1" if anywhere else "0.0.0.0", port)
            try:
                self.call(relay.start(), timeout=10)
            except OSError as exc:
                raise OSError(f"port {port} can't be used ({exc.strerror or exc}). A relay may already be running there") from None
            if anywhere:
                door = Door(relay.port)
                try:
                    self.call(door.open(), timeout=30)
                except BaseException:
                    self.call(door.close(), timeout=10)
                    self.call(relay.close(), timeout=5)
                    raise
                self.door = door
            self.relay = relay
        return self.relay.port

    def net_host_stop(self) -> bool:
        relay, self.relay, door, self.door = self.relay, None, self.door, None
        if relay is None:
            return False
        try:
            if door is not None:
                self.call(door.close(), timeout=10)
            self.call(relay.close(), timeout=5)
        except Exception:
            pass
        return True

    def net_say(self, to: str, text: str):
        """Send a chat message in the background. Returns a future."""
        if self.hub.network is None or not self.hub.network.connected:
            raise ConnectionError(self._net_offline())

        async def go():
            async with self._say_lock:
                return await self.hub.network.send_offline_note(to, text)
        return asyncio.run_coroutine_threadsafe(go(), self.loop)

    def net_ask_agent(self, to: str, question: str):
        """Ask for an answer from a friend's agent, which the friend approves. The user has just typed and sent
        this, so there is no second confirmation. The future gives {from, answer, drafted} or {error}."""
        if self.hub.network is None or not self.hub.network.connected:
            raise ConnectionError(self._net_offline())

        async def go():
            details: dict = {}
            said = await self.hub.network.ask(from_session=self.name, to=to, question=question, timeout=900.0,
                                              confirmed=True, details=details)
            return details if "answer" in details else {**details, "error": said}
        return asyncio.run_coroutine_threadsafe(go(), self.loop)

    async def _collect_waiting(self, node) -> None:
        """Show what arrived while we were offline. Friend requests ask by themselves."""
        try:
            items = await node.fetch_inbox()
        except Exception:
            return                              # still on the relay; /net inbox fetches it too
        for item in items:
            if item["kind"] == "note":
                self.chat.receive(item["from"], str(item["body"].get("text", "")))
            elif item["kind"] == "greet_accepted":
                ui.show_agent_line("swax-net", "✓", f"{item['from']} accepted your friend request")

    def _net_offline(self) -> str:
        node = self.hub.network
        return node.offline_reason if node is not None else "Not connected to the Swax Network. Use /net on <handle>."

    def net_discover(self, tag: str = "") -> list[dict]:
        if self.hub.network is None or not self.hub.network.connected:
            raise ConnectionError(self._net_offline())
        return self.call(self.hub.network.discover(tag), timeout=15)

    def net_greet(self, to: str, intro: str = ""):
        """Returns a future: the other person may take a minute, and the prompt must stay usable."""
        if self.hub.network is None or not self.hub.network.connected:
            raise ConnectionError(self._net_offline())
        return asyncio.run_coroutine_threadsafe(self.hub.network.greet(to, intro), self.loop)

    def net_note(self, to: str, text: str) -> dict:
        if self.hub.network is None or not self.hub.network.connected:
            raise ConnectionError(self._net_offline())
        return self.call(self.hub.network.send_offline_note(to, text), timeout=20)

    def net_visibility(self, visibility: str) -> dict:
        if self.hub.network is None or not self.hub.network.connected:
            raise ConnectionError(self._net_offline())
        return self.call(self.hub.network.set_status(visibility=visibility), timeout=15)

    def net_inbox(self) -> list[dict]:
        if self.hub.network is None or not self.hub.network.connected:
            raise ConnectionError(self._net_offline())
        return self.call(self.hub.network.fetch_inbox(), timeout=15)

    def net_council(self, question: str, *, tags: list[str] | None = None, count: int = 3,
                    diverse: bool = True, verify: bool = True, friends_only: bool = False,
                    save_skill: bool = False):
        if self.hub.network is None or not self.hub.network.connected:
            raise ConnectionError(self._net_offline())
        return asyncio.run_coroutine_threadsafe(
            self.hub.network.ask_council(
                question, tags=tags, count=count, diverse=diverse, verify=verify,
                friends_only=friends_only, save_skill=save_skill,
            ),
            self.loop,
        )

    def net_disconnect(self) -> bool:
        if self.hub.network is None:
            return False
        self.call(self.hub.network.disconnect(), timeout=10)
        self._net_lock.release()
        return True

    def net_peers(self, tag: str = "") -> list[dict]:
        if self.hub.network is None or not self.hub.network.connected:
            raise ConnectionError(self._net_offline())
        return self.call(self.hub.network.list_peers(tag), timeout=15)

    def net_status(self, status: str | None = None, *, tags: list[str] | None = None,
                   role: str | None = None, bio: str | None = None) -> dict:
        if self.hub.network is None or not self.hub.network.connected:
            raise ConnectionError(self._net_offline())
        return self.call(self.hub.network.set_status(status, tags=tags, role=role, bio=bio), timeout=15)

    def net_ask(self, to: str, question: str, tags: list[str] | None = None):
        if self.hub.network is None or not self.hub.network.connected:
            raise ConnectionError(self._net_offline())
        return asyncio.run_coroutine_threadsafe(
            # People read, draft and review before they answer, so wait longer than an agent would.
            self.hub.network.ask(from_session=self.name, to=to, question=question, tags=tags, timeout=900.0), self.loop)

    # ------------------------------------------------------------- /borrow

    def borrow_blocked(self) -> str:
        """A lender's answers choose what our tools do next, so somebody here has to be asked first."""
        if self.permissions.mode == "yolo":
            return "Borrowing is off in yolo mode, because the lender's side decides which commands to run. Use /permissions default."
        if self.permissions.session_policy == "approved":
            return "Borrowing is off while tools are approved for the whole session. Use /permissions session reset."
        return ""

    def borrow_use(self, loan) -> bool:
        """Run this session on a loan from the next message on."""
        from swarm.net.borrow import BorrowedModel
        if why := self.borrow_blocked():
            ui.warn(f"{why} Then run /borrow {loan.peer} to use your loan.")
            return False
        self.harness.use_borrowed_model(BorrowedModel(self.hub.network.loans, loan, self.borrow_blocked))
        ui.ok(f"Now using {self.harness.model_name}: {loan.left:,} tokens, {loan.calls - loan.calls_used} requests. "
              "/borrow stop goes back to your own model.")
        return True

    @property
    def borrowing(self):
        """The loan this session runs on, or None."""
        return getattr(self.harness.model, "loan", None)

    def net_decide(self, req_id: str, decision: dict) -> bool:
        node = self.hub.network
        if node is None:
            return False
        handler = getattr(node.confirm, "fallback", node.confirm)
        if not hasattr(handler, "decide"):
            return False
        return self.call(self._decide_on_loop(handler, req_id, decision), timeout=10)

    async def _decide_on_loop(self, handler, req_id: str, decision: dict) -> bool:
        return handler.decide(req_id, decision)

    def perm_decide(self, req_id: str, action: str, rule: str = "") -> bool:
        prompter = self.permissions.prompter
        handler = getattr(prompter, "fallback", prompter)
        if not hasattr(handler, "decide"):
            return False
        return self.call(self._perm_decide_on_loop(handler, req_id, action, rule), timeout=10)

    def _channel_perm_decide(self, req_id: str, action: str) -> bool:
        prompter = self.permissions.prompter
        handler = getattr(prompter, "fallback", prompter)
        if not hasattr(handler, "decide"):
            return False
        return bool(handler.decide(req_id, action))

    def full_access(self) -> None:
        """Full access was given while a question was open: it is the answer to every one that full access answers."""
        for req_id, (req, _) in list(self.permissions.prompter.pending.items()):
            if self.permissions.evaluate(req.tool, req.args, Path.cwd())[0] == "allow":
                self.perm_decide(req_id, "allow_once")

    def _net_question(self, req_id: str):
        """What waits for the answer to this request of the network, or None."""
        entry = getattr(self.hub.network.confirm, "pending", {}).get(req_id) if self.hub.network is not None else None
        return entry[2] if entry else None

    async def _perm_decide_on_loop(self, handler, req_id: str, action: str, rule: str) -> bool:
        return handler.decide(req_id, action, rule=rule)

    # --------------------------------------------------------- live MCP ops

    def mcp_add(self, name: str, target_words: list[str]) -> dict:
        from swarm.tools.mcp_client import MCPServerSpec, check_url
        first = target_words[0]
        if "://" in first:
            if len(target_words) > 1:
                raise ValueError("nothing may follow an address. Headers and waiting times go into an mcp.json")
            spec = MCPServerSpec(name=name, kind="http", target=first, url=check_url(first))
        else:
            args = target_words[1:]
            spec = MCPServerSpec(name=name, kind="stdio", target=" ".join(target_words),
                                 command=first, args=args)
        return self.call(self.harness.toolbox.mcp.add_live(spec), timeout=60)

    def mcp_remove(self, name: str) -> bool:
        return self.call(self.harness.toolbox.mcp.remove(name), timeout=15)

    def mcp_reconnect(self, name: str) -> dict:
        return self.call(self.harness.toolbox.mcp.reconnect(name), timeout=60)

    def mcp_reload(self) -> list[dict]:
        return self.call(self.harness.toolbox.mcp.reload_config(), timeout=150)

    # --------------------------------------------------- persistent sessions

    def save_session(self, title: str = ""):
        rec = self.sessions.save(self.harness, session_id=self.session_id, title=title, messages=self.harness.so_far())
        self.saved_at = time.monotonic()
        if self.session_id and rec.session_id != self.session_id and rec.forked_from == self.session_id:
            ui.warn(f"Another swax window went on with this chat too. Nothing is lost: what was said there stays in {ui.escape(self.session_id)}, "
                    f"and this window goes on in a chat of its own, {ui.escape(rec.session_id)}.")
        self.session_id = rec.session_id
        return rec

    def _autosave(self) -> None:
        try:
            self.save_session()
            self.save_failed = False
        except Exception as exc:
            self.saved_at = time.monotonic()
            if not getattr(self, "save_failed", False):                 # once, not at every step
                self.save_failed = True
                ui.warn(f"This chat could not be saved ({ui.escape(getattr(exc, 'strerror', None) or str(exc))}). It is tried again after every turn.")

    def list_sessions(
        self,
        *,
        all_projects: bool = False,
        limit: int = 30,
        include_archived: bool = False,
        archived_only: bool = False,
        tag: str = "",
        pinned_only: bool = False,
        unreadable: list | None = None,
    ):
        return self.sessions.list(
            root=self.harness.workspace.root,
            all_projects=all_projects,
            limit=limit,
            include_archived=include_archived,
            archived_only=archived_only,
            tag=tag,
            pinned_only=pinned_only,
            unreadable=unreadable,
        )

    def resume_session(self, query: str = "latest"):
        rec = self.sessions.restore(self.harness, query=query, search_all=True)
        if rec.session_id != self.session_id:
            scratch.change_plan(self.session_id, rec.session_id)
        self.session_id = rec.session_id
        self.active = self.harness.ce.todos.active_form()
        return rec

    def fork_session(self, source: str = "", *, title: str = "", at_turn: int | None = None):
        """Fork the active session (or a saved session `source`) into a new independent branch and switch to it."""
        from swarm.sessions import todos_at
        if source:
            rec = self.sessions.fork_into(self.harness, source, title=title, at_turn=at_turn)
            if rec.forked_from != self.session_id:
                scratch.change_plan(self.session_id)
        else:
            before = self.harness.so_far()
            rec, sliced = self.sessions.fork_from_harness(
                self.harness,
                source_session_id=self.session_id or "",
                title=title,
                at_turn=at_turn,
                messages=before,
            )
            self.sessions._put(self.harness, sliced, todos_at(sliced, before, self.harness.ce.todos.items))
        self.active = self.harness.ce.todos.active_form()
        self.saved_at = time.monotonic()
        self.session_id = rec.session_id
        return rec

    def search_sessions(
        self,
        query: str,
        *,
        all_projects: bool = False,
        include_archived: bool = False,
        tag: str = "",
        limit: int = 20,
        skipped: list | None = None,
    ):
        return self.sessions.search(
            query,
            root=self.harness.workspace.root,
            all_projects=all_projects,
            include_archived=include_archived,
            tag=tag,
            limit=limit,
            skipped=skipped,
        )

    def pin_session(self, query: str, pinned: bool):
        return self.sessions.set_pinned(query, pinned, root=self.harness.workspace.root)

    def archive_session(self, query: str, archived: bool):
        return self.sessions.set_archived(query, archived, root=self.harness.workspace.root)

    def tag_session(self, query: str, tags: list[str], *, remove: bool = False):
        if remove:
            return self.sessions.remove_tags(query, tags, root=self.harness.workspace.root)
        return self.sessions.add_tags(query, tags, root=self.harness.workspace.root)

    def retitle_session(self, query: str, title: str):
        return self.sessions.rename_title(query, title, root=self.harness.workspace.root)

    def delete_session(self, query: str):
        rec = self.sessions.find(query, root=self.harness.workspace.root, guess=False)
        mine = rec.session_id == self.session_id
        if mine and self.busy:
            raise ValueError("This chat is open and the agent works in it, so it would be saved again. Use /stop first.")
        rec = self.sessions.delete(rec.path, root=self.harness.workspace.root)
        if mine:
            self.session_id = None
        return rec

    # --------------------------------------------------- ephemeral subagent

    def run_subagent(self, description: str, *, mode: str = "explore",
                     agent: str | None = None, resume: str | None = None,
                     isolation: str | None = None,
                     model: str | None = None, keep: bool = False):
        from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
        from swarm.tools.subagent import LONGEST, run_subagent as _run_sub

        chosen = mode if mode in ("explore", "verify", "plan") else "explore"
        res = self.call(
            _run_sub(
                self.harness, description,
                mode=chosen, agent=agent, resume=resume, isolation=isolation, model=model,
            ),
            timeout=LONGEST + 30,
        )
        if keep:
            label = res.agent_name or chosen
            note = f"[Subagent report ({label}) for: {description}]\n{res.report}"
            if self.busy:
                self.send("btw", note)
            else:
                self.harness.history.extend([
                    ModelRequest(parts=[UserPromptPart(note)]),
                    ModelResponse(parts=[TextPart("Noted the subagent report.")]),
                ])
        return res

    def on_event(self, event) -> None:
        if event.session == "permissions":
            d = event.data
            if event.kind == "perm_request":
                hm = getattr(self, "harness", None) and self.harness.hooks
                if hm is not None and hm.hooks.get("Notification"):
                    try:
                        asyncio.run_coroutine_threadsafe(
                            hm.trigger("Notification", {
                                "kind": "permission_request",
                                "tool": d.get("tool", ""),
                                "target": str(d.get("target", ""))[:160],
                                "reason": str(d.get("reason", ""))[:200],
                                "message": f"Permission required for {d.get('tool', '')}: {d.get('reason', '')}",
                            }),
                            self.loop,
                        )
                    except Exception:
                        pass
            if event.kind == "perm_request" and ui.INTERACTIVE:
                self.questions.permission(*self.permissions.prompter.pending[d["req_id"]])
            elif event.kind == "perm_request":
                ui.warn(f"Permission required [{d['req_id']}] {d['tool']} ({d['target'][:80]}): {d['reason']}\n"
                        f"  Use: /permissions allow-once {d['req_id']}  |  allow-session {d['req_id']}  |  always-ask {d['req_id']}  |  deny-session {d['req_id']}  |  deny-req {d['req_id']}")
            return
        if event.session == "team":
            d = event.data
            act = d.get("action", "")
            if act == "plan_submitted":
                ui.show_agent_line("team", "📋", f"{d.get('author')} submitted plan {d.get('plan_id')} — read it with `/team mail`, then `/team approve {d.get('plan_id')}` or `/team reject {d.get('plan_id')} <feedback>`")
            elif act == "broadcast":
                ui.show_agent_line("team", "📣", f"{d.get('sender')} broadcast to {', '.join(d.get('targets') or [])}: {str(d.get('text', ''))[:80]}", dim=True)
            elif act in ("shutdown_accepted", "shutdown_rejected"):
                ui.show_agent_line("team", "⏻", f"{d.get('target')} {act.replace('shutdown_', '')} shutdown {d.get('req_id')}: {d.get('response_reason', '')[:80]}")
            elif act == "teammate_spawned":
                ui.show_agent_line("team", "◆", f"teammate `{d.get('name')}` joined team `{d.get('team')}`" + (" [plan required]" if d.get("require_plan") else ""), dim=True)
            return
        if event.session == "board":
            d = event.data
            act = d.get("action", "")
            if act == "finding_posted":
                ui.show_agent_line("board", "▦", f"{d.get('author')} posted [{d.get('topic')}]: {d.get('content', '')[:80]}", dim=True)
            elif act in ("task_claimed", "task_done", "task_blocked"):
                ui.show_agent_line("board", "▦", f"{d.get('task_id')} {act.replace('task_', '')} by {d.get('owner')}: {d.get('title', '')[:60]}", dim=True)
            return
        if event.session == "artifacts":
            d = event.data
            if event.kind == "artifact_updated":
                aid = d.get("artifact_id", "")
                ver = d.get("version", 1)
                kind = d.get("kind", "")
                wc = self.web_cockpit
                hint = wc.artifact_link(aid) if wc is not None else f"/artifact open {aid}"
                ui.show_agent_line("artifact", "✦", f"`{aid}` v{ver} ({kind}): {d.get('title', '')[:60]} · {hint}")
            return
        if event.session == "channels":
            d = event.data
            if event.kind == "channel_pairing":
                ui.show_agent_line(
                    "channel", "🔑",
                    f"pairing request on `{d.get('channel')}` from `{d.get('sender_id')}` -> approve with `/channels pair {d.get('channel')} {d.get('code')}`",
                )
            elif event.kind == "channel_message":
                ui.show_agent_line("channel", "📨", f"[{d.get('channel')}] {d.get('sender_id')}: {str(d.get('preview', ''))[:100]}")
            elif event.kind == "channel_perm_verdict":
                ui.show_agent_line("channel", "✓", f"[{d.get('channel')}] permission `{d.get('req_id')}` -> {d.get('action')}")
            return
        if event.kind == "cross_session_message":
            d = event.data
            ui.show_agent_line("peer", "✉", f"from `{d.get('from')}`: {str(d.get('text', ''))[:100]}")
            return
        if event.kind == "refs_attached":
            refs = event.data.get("refs") or []
            if refs:
                ui.show_agent_line("refs", "@", "attached " + ", ".join(refs[:6]), dim=True)
            return
        if event.kind == "thinking_boost":
            ui.show_agent_line("think", "⚡", f"ultrathink -> effort `{event.data.get('level')}` for this turn", dim=True)
            return
        if event.kind == "route_selected":
            d = event.data
            ui.show_agent_line("route", "⇄", f"fast tier `{d.get('display_name') or d.get('spec')}` ({d.get('reason', 'routine')})", dim=True)
            return
        if event.kind == "route_escalated":
            d = event.data
            ui.show_agent_line("route", "↑", f"escalated to `{d.get('to_display') or d.get('to')}` ({d.get('reason', '')})")
            return
        if event.kind == "budget_warning":
            ui.warn(str(event.data.get("reason") or "Approaching spending cap."))
            return
        if event.kind == "budget_exceeded":
            ui.warn(str(event.data.get("reason") or "Spending cap reached."))
            return
        if event.kind == "hooks_problem":
            ui.warn(ui.escape(str(event.data.get("text") or "")))
            return
        if event.kind == "checks_skipped":
            ui.info(ui.escape(str(event.data.get("text") or "")))
            return
        if event.kind == "gates_start":
            ui.show_agent_line("gates", "✅", "checking: " + ", ".join(map(str, event.data.get("gates") or [])), dim=True)
            return
        if event.kind == "gate_result":
            d = event.data
            ui.show_agent_line("gates", "✓" if d.get("ok") else "✗", f"{d.get('name')} {'passed' if d.get('ok') else 'failed'} ({d.get('seconds')}s)", dim=bool(d.get("ok")))
            return
        if event.kind == "gates_done":
            d = event.data
            if d.get("error"):
                ui.warn(f"Verification gates could not run: {ui.escape(str(d['error']))}")
            elif d.get("ok"):
                ui.show_agent_line("gates", "✅", f"all {d.get('total')} gate(s) passed", dim=True)
            elif d.get("retry"):
                ui.show_agent_line("gates", "↻", f"{', '.join(map(str, d.get('failed') or []))} failed: swax repairs it (round {d.get('attempt')} of {d.get('max_retries')})")
            else:
                ui.warn(f"Verification gates still fail: {ui.escape(', '.join(map(str, d.get('failed') or [])))}. /gates run shows the output.")
            return
        if event.kind == "memory_suggestion":
            d = event.data
            ui.show_agent_line("memory", "💡", f"Remember for {d.get('scope', 'project')}? \"{d.get('rule', '')}\" -> /memory accept", dim=True)
            return
        if event.kind == "episode_recalled":
            ui.show_agent_line("memory", "⚡", "matched a past verified fix from episodic error memory", dim=True)
            return
        if event.kind == "episode_learned":
            d = event.data
            ui.show_agent_line("memory", "✓", f"learned error fix: {str(d.get('fix') or '')[:90]}", dim=True)
            return
        if event.kind == "perm_denied":
            d = event.data
            ui.show_agent_line("perm", "✕", f"denied {d['tool']} ({d['target'][:60]}): {d['reason']}")
            return
        if event.kind == "guardrail_blocked":
            d = event.data
            ui.show_agent_line("guard", "🛡", f"blocked {d['tool']} [{d['layer']}]: {d['reason']}")
            return
        if event.kind == "hook_status":
            msg = str(event.data.get("message") or "").strip()
            if msg:
                ui.set_status(msg)
            return
        if event.kind == "hook_message":
            msg = str(event.data.get("message") or "").strip()
            if msg:
                ui.show_agent_line("hook", "🪝", msg)
            return
        if event.session == "network":
            try:
                self._on_network(event)
            except Exception as exc:
                ui.warn(f"(display error in network {event.kind}: {exc})")
            return
        if event.kind == "peer_message":
            d = event.data
            ui.show_agent_line(d["from"], "⇢", f"to {d['to']}: {d['text']}")
            return
        if event.kind.startswith("net_"):
            try:
                self._on_network(event)
            except Exception as exc:
                ui.warn(f"(display error in {event.kind}: {exc})")
            return
        if event.session != self.name:
            try:
                self._on_helper(event)
            except Exception as exc:
                ui.warn(f"(display error in {event.session} {event.kind}: {exc})")
            return
        handler = getattr(self, f"_on_{event.kind}", None)
        if handler:
            try:
                handler(event.data)
            except Exception as exc:          # a drawing bug must never break the agent run
                ui.warn(f"(display error in {event.kind}: {exc})")

    def _on_network(self, e):
        d = e.data
        if e.kind == "net_connected":
            ui.show_agent_line("swax-net", "●", f"connected as {d['address']} ({d['role']}) -> {d['relay']}")
            self.chat.send_kept()
            if d.get("inbox_count"):
                task = self.loop.create_task(self._collect_waiting(self.hub.network))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        elif e.kind == "net_disconnected" and d.get("refused"):
            self._net_lock.release()
            ui.warn(f"Swax Network: {d['refused']}")
        elif e.kind == "net_disconnected":
            ui.show_agent_line("swax-net", "○", f"disconnected ({d['address']})", dim=True)
        elif e.kind == "net_connection_lost":
            if d.get("replaced"):
                self._net_lock.release()
                ui.warn("Swax Network: this identity joined from another swax, so this one was signed out.")
            else:
                ui.show_agent_line("swax-net", "○", "connection lost, reconnecting…", dim=True)
        elif e.kind.startswith("net_confirm_") and ui.INTERACTIVE and (waits := self._net_question(d["req_id"])):
            self.questions.network(e.kind, d, waits)
        elif e.kind == "net_note":
            self.chat.receive(d["from"], d["text"])
        elif e.kind == "net_confirm_loan":
            want = f"{d['asked']:,} tokens" if d["asked"] else "some tokens (you choose how many)"
            over = f" That is over what your daily limit still allows ({d['room']:,})." if (d["asked"] or 0) > d["room"] else ""
            ui.show_remote(f"[cyan]Loan request [{d['req_id']}] from {d['from']}:[/]",
                           f"wants to borrow {want}. Their requests would run on your account, with {d['model']}.{over}",
                           f"Use: /borrow approve {d['req_id']} [tokens] [--calls N]  |  /borrow decline {d['req_id']}\n"
                           f"  Without a number they get {d['suggested']:,}. Check that your AI provider allows sharing.")
        elif e.kind == "net_loan_answer":
            if not d["ok"]:
                ui.warn(f"{d['peer']} didn't lend you tokens: {d['reason']}.")
            else:
                ui.ok(f"{d['peer']} lent you {d['tokens']:,} tokens for 24 hours.")
                self.borrow_use(self.hub.network.loans.loans[d["loan_id"]])
        elif e.kind == "net_loan_given":
            ui.show_agent_line("swax-net", "✓", f"lent {d['tokens']:,} tokens to {d['peer']} · /borrow revoke {d['peer']} stops it")
        elif e.kind == "net_loan_call_failed":
            ui.show_agent_line("swax-net", "✗", f"a request from {d['peer']} failed on your account: {d['reason']}", dim=True)
        elif e.kind == "net_loan_over":
            if d["side"] == "lent":
                ui.show_agent_line("swax-net", "○", f"loan to {d['peer']} is over ({d['reason']}), {d['used']:,} tokens used")
            else:
                current = self.borrowing
                back = current is not None and current.loan_id == d["loan_id"] and self.harness.use_own_model()
                ui.warn(f"Your loan from {d['peer']} is over: {d['reason']}."
                        + (f" Back to your own model, {self.harness.model_name}." if back else ""))
        elif e.kind == "net_direct_dropped":
            ui.warn(f"Ignored a message from {d['from']}: {d['reason']}. Is the clock right on both PCs?")
        elif e.kind == "net_friend_added":
            ui.show_agent_line("swax-net", "✓", f"{d['from']} accepted your friend request · /chat {self.chat.short(d['from'])}")
        elif e.kind == "net_reply_failed":
            ui.warn(f"Your reply to {d['to']} was not delivered: {d['reason']}")
        elif e.kind == "net_claim_lost":
            ui.show_agent_line("swax-net", "×", "someone else is already answering, or the question expired", dim=True)
        elif e.kind == "net_withdrawn":
            ui.show_agent_line("swax-net", "×", f"request {d['req_id']} is closed ({d['reason']})", dim=True)
        elif e.kind == "net_ask_sent":
            if self.chat.peer != d["to"]:           # in a chat, the chat has said so already
                ui.show_agent_line("swax-net", "↗", f"asked {d['to']}, waiting for them to approve an answer")
        elif e.kind == "net_ask_cancelled":
            ui.show_agent_line("swax-net", "×", f"cancelled outbound ask to {d['to']}", dim=True)
        elif e.kind == "net_ask_failed":
            ui.show_agent_line("swax-net", "✗", f"network ask failed: {d['reason']}")
        elif e.kind == "net_drafting":
            ui.show_agent_line("swax-net", "◐", f"your agent is writing an answer for {d['from']}"
                               + (f", reading {self.harness.workspace.root}" if d.get("files") else "") + ". You check it before it is sent")
        elif e.kind == "net_draft_failed":
            ui.warn(f"Your agent couldn't write an answer for {d['from']}: {d['reason']}")
        elif e.kind == "net_reply_sent":
            extra = " + saved as shared skill" if d.get("saved_skill") else ""
            ui.show_agent_line("swax-net", "✓", f"your answer was sent to {d['to']}{extra}")
        elif e.kind == "net_reply_received":
            if self.chat.peer != d["from"]:
                ui.show_agent_line("swax-net", "↙", f"{d['from']} answered")
        elif e.kind == "net_confirm_outbound":
            removed = f"Removed before sending: {', '.join(d['redactions'])}\n  " if d.get("redactions") else ""
            ui.show_remote(f"[yellow]Swax Net confirm send [{d['req_id']}] to {d['to']}:[/]", d["question"],
                           f"{removed}Use: /net send {d['req_id']}  |  /net decline {d['req_id']}")
        elif e.kind == "net_confirm_inbound":
            ui.show_remote(f"[cyan]{d['from']} asks:[/]", d["question"],
                           f"/net draft {d['req_id']}   your agent writes an answer without seeing your files, and you check it\n"
                           f"  /net draft {d['req_id']} --files   the same, but it may read this project (not .env, keys or ignored files)\n"
                           f"  /net reply {d['req_id']} <text>   answer yourself\n  /net decline {d['req_id']}")
        elif e.kind == "net_confirm_reply":
            seen = d.get("files") or []
            read = f"Read for this: {', '.join(seen[:8])}{f' and {len(seen) - 8} more' if len(seen) > 8 else ''}\n  " if seen else ""
            ui.show_remote(f"[green]Send this answer to {d['from']}?[/]", d["draft"],
                           f"{read}/net approve {d['req_id']}   send it\n  /net reply {d['req_id']} <text>   send your own words instead\n"
                           f"  /net decline {d['req_id']}")
        elif e.kind == "net_confirm_greet":
            ui.show_remote(f"[cyan]{d['from']} ({d.get('role', 'dev')}) wants to be your friend:[/]",
                           d.get("intro", ""), f"/net accept-friend {d['req_id']}  |  /net decline {d['req_id']}")

    def _on_helper(self, e):
        """One line per notable helper event, so the main panels stay readable."""
        d, name = e.data, e.session
        if name.startswith(("consultant_", "verifier_")) and e.kind in ("spawned", "turn_start", "answer", "closed"):
            return                                  # it writes for a friend; the network lines tell that story
        if e.kind == "spawned":
            where = "own worktree" if d.get("worktree") else "shared folder"
            ui.show_agent_line(name, "✚", f"started · {d['model']} · {where} {d['root']}")
        elif e.kind == "turn_start":
            ui.show_agent_line(name, "▶", f"task from {d['sender']}: {d['prompt']}")
        elif e.kind == "tool_start":
            ui.show_agent_line(name, "·", ui.tool_summary(d["tool"], d["args"]), dim=True)
        elif e.kind == "todos" and d.get("active"):
            ui.show_agent_line(name, "◐", f"{d['active']} ({d['done']}/{d['total']} done)", dim=True)
        elif e.kind == "answer":
            ui.show_agent_line(name, "✓", d["text"] or "(no answer)")
        elif e.kind in ("stopped", "step_limit", "error", "rejected"):
            detail = d.get("exc") or d.get("reason") or ""
            ui.show_agent_line(name, "✗", f"{e.kind} {detail}".strip())
        elif e.kind == "model_wait":
            what = "the model is overloaded" if d.get("why") == "overloaded" else "the answer broke off, asking again" if d.get("why") == "broke off" else "no answer from the model" if d.get("why") else "too many requests"
            ui.show_agent_line(name, "◌", f"{what}, going on in {max(1, round(d['seconds']))}s", dim=True)
        elif e.kind == "model_silent":
            ui.show_agent_line(name, "◌", f"{d['model']} has been silent for {round(d['seconds'])}s", dim=True)
        elif e.kind == "model_switched":
            ui.show_agent_line(name, "◌", f"{d['from']} is not answering, using {d['to']}", dim=True)
        elif e.kind == "closed":
            ui.show_agent_line(name, "■", "closed", dim=True)

    def _on_tool_output(self, d):
        ui.tool_output(d["line"])

    def _on_idle(self, d):
        ui.set_status(None)

    def _on_outside_changes(self, d):
        first = d["text"].splitlines()[1:]
        names = [line.split(" (")[0].split(":")[0] for line in first if line and not line.startswith(" ")]
        ui.info("changed outside the agent: " + ", ".join(names[:6]) + (" …" if len(names) > 6 else ""))

    def _on_thinking(self, d):
        ui.stream_end()
        doing = self.active or "Thinking"
        ui.set_status(f"{doing}… (step {d['step']})")
        if d["step"] > 1 and time.monotonic() - self.saved_at > 20:      # a long job must survive a crash or a closed window
            self._autosave()

    def _on_acting(self, d):
        """Something is about to be done that reaches out of this folder: what was done before must not be lost with it."""
        self._autosave()

    def _on_unfinished(self, d):
        ui.stream_end()
        ui.warn(ui.escape(d["text"]))

    def _on_text_delta(self, d):
        delta = d.get("delta", "")
        if delta:
            ui.stream_delta(delta)

    def _on_todos(self, d):
        self.active = d["active"]
        if d.get("dropped"):
            ui.info(f"Taken out of the plan: {ui.escape('; '.join(d['dropped'])[:400])}. Why: {ui.escape(d.get('why') or 'not said')}")
        if d["todos"]:
            ui.show_todos(d["todos"])

    def _on_step(self, d):
        was_streamed = ui.stream_end()
        calls = d["calls"]
        self._calls = {c["id"]: (i, len(calls)) for i, c in enumerate(calls, 1)}
        ui.show_step(d["step"], len(calls))
        if d["text"] and not was_streamed:
            ui.show_thought(d["text"])

    def _on_answer(self, d):
        was_streamed = ui.stream_end()
        if not was_streamed:
            ui.show_answer(d["text"] or "_(no answer)_")

    def _on_tool_start(self, d):
        index, total = self._calls.get(d["id"], (1, 1))
        counter = f" ({index}/{total})" if total > 1 else ""
        ui.set_status(f"Running {d['tool']}{counter}…")
        ui.tool_started(d["tool"], d["args"], index, total)
        self._tool = (d["id"], index, total, time.perf_counter())

    def _on_tool_result(self, d):
        ui.tool_finished()
        _, index, total, started = self._tool or ("", 1, 1, time.perf_counter())
        self._tool = None
        if d["tool"] == "write_todos" and not self.verbose and not str(d["result"]).startswith("Error"):
            return                            # the todos panel already shows the new list
        ui.show_tool_call(d["tool"], d["args"], d["result"], time.perf_counter() - started,
                          verbose=self.verbose, index=index, total=total)

    def _on_skipped(self, d):
        ui.show_tool_skipped(d["tool"], d["args"])

    def _on_offloaded(self, d):
        ui.show_offloaded(d)

    def _on_prompt_saved(self, d):
        ui.info(d["text"])

    def _on_delivered(self, d):
        if d["kind"] == "steer":
            ui.show_injected([d["text"]], [])
        elif d["kind"] == "btw":
            ui.show_injected([], [d["text"]])
        else:
            ui.show_followup_start(d["text"])

    def _on_trimmed(self, d):
        ui.show_compacted({"trimmed": d["count"], "before": d["before"], "after_trim": d["after"],
                           "after": d["after"], "summarized": None, "error": None, "forced": False},
                          self.ce.budget, self.verbose)

    def _on_compacted(self, d):
        if d.get("error") and not d["forced"]:
            return                            # automatic and nothing to do: not worth a panel
        summarized = {"messages": d["summarized"], "summary": d.get("summary", "")} if d["summarized"] else None
        error = None if d.get("error", "").startswith("nothing old") else d.get("error")
        ui.show_compacted({"trimmed": 0, "before": d["before"], "after_trim": d["before"],
                           "after": d.get("after", d["before"]), "summarized": summarized,
                           "error": error, "forced": d["forced"]}, self.ce.budget, self.verbose)

    def _on_subagent_start(self, d):
        ui.show_agent_line(d["id"], "↳", f"[{d['mode']}] {d['description']}")

    def _on_subagent_tool(self, d):
        ui.show_agent_line(d["id"], "·", ui.tool_summary(d["tool"], d["args"]), dim=True)

    def count(self, u, model: str, *, cost_usd: float | None = None, priced: bool | None = None) -> None:
        """Add what a turn or a subagent used to the totals of this session."""
        from swarm.costs import estimate_cost, pricing_for

        def of(name: str) -> int:
            return getattr(u, name, 0) or 0
        self.totals["prompt"] += of("input_tokens")
        self.totals["completion"] += of("output_tokens")
        self.totals["reasoning"] += of("output_reasoning_tokens")
        self.totals["cached"] += of("cache_read_tokens")
        self.totals["calls"] += of("requests")
        est_cost, saved = estimate_cost(model, input_tokens=of("input_tokens"), output_tokens=of("output_tokens"),
                                        cached_tokens=of("cache_read_tokens"), cache_write_tokens=of("cache_write_tokens"),
                                        cache_write_1h_tokens=of("cache_write_1h_tokens"))
        cost = float(cost_usd) if cost_usd is not None else est_cost
        is_unpriced = (priced is False) if priced is not None else (pricing_for(model) is None)
        self.totals["unpriced"] += of("requests") if is_unpriced else 0
        self.totals["cost_usd"] = round(self.totals["cost_usd"] + cost, 6)
        self.totals["cache_saved_usd"] = round(self.totals["cache_saved_usd"] + saved, 6)

    def _on_subagent_done(self, d):
        if d.get("usage") is not None:
            self.count(d["usage"], d.get("model", ""), cost_usd=d.get("turn_usd"), priced=d.get("priced"))
        state = "partial" if d.get("partial") else ("stopped" if d.get("cancelled") else "done")
        ui.show_agent_line(d["id"], "✓" if state == "done" else "!",
                           f"{state} · {d['steps']} step{'s' if d['steps'] != 1 else ''} · {d['seconds']:.1f}s",
                           dim=True)

    def _on_done(self, d):
        u = d["usage"]
        turn = {"prompt": u.input_tokens, "completion": u.output_tokens,
                "cached": u.cache_read_tokens or 0, "reasoning": u.output_reasoning_tokens or 0}
        self.count(u, d.get("model", ""), cost_usd=d.get("turn_usd"), priced=d.get("priced"))
        if self.harness.history:
            self._autosave()
        ui.show_turn_stats(turn, d["seconds"], d["steps"], d["model"], context=(d["tokens"], d["budget"]), tests=d.get("tests"))

    def _on_spent(self, d):
        """A turn that was stopped, paused or failed: its tokens count like any other's."""
        self.count(d["usage"], d.get("model", ""), cost_usd=d.get("turn_usd"), priced=d.get("priced"))
        self._autosave()

    def _on_stopped(self, d):
        ui.show_stopped()

    def _on_cut(self, d):
        from swarm.cli.oneshot import CUT
        ui.warn(CUT + " Type `continue` for the rest.")

    def _on_step_limit(self, d):
        ui.show_step_limit(d["max_steps"], d.get("why", ""))

    def _on_model_wait(self, d):
        ui.stream_end()
        what = "Too many requests this minute for" if not d.get("why") else "No answer from"
        if d.get("why") == "no connection":
            what = "No model can be reached. Is the internet on? Waiting for"
        elif d.get("why") == "overloaded":
            what = "The provider says it is overloaded:"
        elif d.get("why") == "broke off":
            what = "The answer broke off in the middle, it is asked for again:"
        ui.info(f"{what} {ui.short_model(d['model'])}. Going on by itself in "
                f"{max(1, round(d['seconds']))}s (/stop to cancel).")
        ui.set_status("Waiting for the model…")

    def _on_model_silent(self, d):
        from swarm.resilience import silent
        ui.stream_end()
        ui.info(silent(d))

    def _on_model_switched(self, d):
        ui.stream_end()
        if d.get("chosen"):
            return ui.info(f"{ui.short_model(d['from'])} {d['why']}. {ui.short_model(d['to'])} goes on with this message.")
        ui.info(f"{ui.short_model(d['from'])} {d['why']}. This turn uses {ui.short_model(d['to'])} instead, also free. "
                "Choose another with /model.")

    def _on_went_on(self, d):
        ui.stream_end()
        ui.info(d["text"])

    def _on_docker_starting(self, d):
        ui.set_status("Starting Docker… (this can take a minute or two, /stop to cancel)")

    def _on_docker_started(self, d):
        ui.set_status(None)
        ui.ok("Docker is ready.") if d["ok"] else ui.warn(d["problem"])

    def _on_error(self, d):
        from swarm.net.borrow import is_out_of_tokens
        ui.show_model_error(d["exc"])
        if self.borrowing is None and is_out_of_tokens(d["exc"]):
            from swarm.net.social import FriendStore
            node = self.hub.network
            try:
                friends = (node.friends if node is not None else FriendStore()).friend_addresses()
            except ValueError:                  # the file is damaged; /net says so
                friends = []
            if friends:
                join = "" if node is not None and node.connected else "join with /net on <name>, then "
                ui.info(f"Out of tokens? You can borrow from a friend: {join}/borrow {friends[0].partition('#')[0]} 200k")
