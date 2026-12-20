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
import threading
import time

from swarm.cli import gui as ui
from swarm.hub import Hub

SESSION = "main"


class Runner:
    def __init__(self, model: str, swarm: bool = False):
        self.verbose = False
        self.totals = {"prompt": 0, "completion": 0, "reasoning": 0, "cached": 0, "calls": 0}
        self._calls: dict[str, tuple[int, int]] = {}      # tool_call_id -> (index, total) of this step
        self._tool: tuple[str, int, int, float] | None = None
        self.active: str | None = None                    # the in_progress todo, for the status line
        self._future = None

        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop_main, daemon=True, name="agent-loop").start()
        self.hub = Hub()
        self.hub.events.subscribe(self.on_event)               # main: full panels; helpers: one line each
        self.session = self.call(self.hub.spawn(SESSION, model, coordinator=swarm))   # connects MCP servers once
        self.harness = self.session.harness                # read-only use: history, toolbox, model name
        self.ce = self.harness.ce

    def _loop_main(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    # ---------------------------------------------------------------- control

    def call(self, coro, timeout: float | None = None):
        """Run a coroutine on the agent loop and wait for its result."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    @property
    def busy(self) -> bool:
        return self._future is not None and not self._future.done()

    def send(self, kind: str, text: str = "", timeout: float | None = 30):
        """A command to the session through the message bus; waits for its result."""
        return self.hub.send(SESSION, kind, text).result(timeout)

    def start(self, prompt: str) -> None:
        """Run a turn in the background; the input line stays open."""
        self._future = self.hub.send(SESSION, "prompt", prompt)

    def run(self, prompt: str) -> None:
        """Run a turn and wait for it (piped input)."""
        self.start(prompt)
        try:
            self._future.result()
        except Exception:
            pass

    def wait(self, timeout: float = 5) -> None:
        if self._future:
            try:
                self._future.result(timeout)
            except Exception:
                pass

    def close(self) -> None:
        try:
            self.call(self.hub.close(), timeout=15)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)

    # ----------------------------------------------------------------- events

    def spawn(self, name: str, model: str | None = None, worktree: bool = False):
        root = self.session.workspace.root
        return self.call(self.hub.spawn(name, model or self.harness.model, root=root, worktree=worktree,
                                        parent=SESSION), timeout=120)

    def send_to(self, name: str, kind: str, text: str = ""):
        """A command to any session. A prompt returns at once; its progress shows as helper lines."""
        future = self.hub.send(name, kind, text, sender="user")
        return future if kind == "prompt" else future.result(30)

    def on_event(self, event) -> None:
        if event.session != SESSION:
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

    def _on_helper(self, e):
        """One line per notable helper event, so the main panels stay readable."""
        d, name = e.data, e.session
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
        doing = self.active or "Thinking"
        ui.set_status(f"{doing}… (step {d['step']})")

    def _on_todos(self, d):
        self.active = d["active"]
        if d["todos"]:
            ui.show_todos(d["todos"])

    def _on_step(self, d):
        calls = d["calls"]
        self._calls = {c["id"]: (i, len(calls)) for i, c in enumerate(calls, 1)}
        ui.show_step(d["step"], len(calls))
        if d["text"]:
            ui.show_thought(d["text"])

    def _on_answer(self, d):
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

    def _on_done(self, d):
        u = d["usage"]
        turn = {"prompt": u.input_tokens, "completion": u.output_tokens,
                "reasoning": u.output_reasoning_tokens or 0}
        self.totals["prompt"] += u.input_tokens
        self.totals["completion"] += u.output_tokens
        self.totals["reasoning"] += u.output_reasoning_tokens or 0
        self.totals["cached"] += u.cache_read_tokens or 0
        self.totals["calls"] += u.requests
        ui.show_turn_stats(turn, d["seconds"], d["steps"], d["model"], context=(d["tokens"], d["budget"]))

    def _on_stopped(self, d):
        ui.show_stopped()

    def _on_step_limit(self, d):
        ui.show_step_limit(d["max_steps"])

    def _on_error(self, d):
        ui.show_model_error(d["exc"])
