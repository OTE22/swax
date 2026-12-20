"""Runner: the agent's asyncio loop in a background thread, and its events turned into panels.

The input line (prompt_toolkit) owns the main thread. Pydantic AI is async, so the
harness lives on its own event loop in a daemon thread. That loop stays up for the
whole session, so MCP servers stay connected between turns.

    main thread                         loop thread
    -----------                         -----------
    runner.start(prompt)   ───────────▶  harness.turn(prompt)
    ce.steer / btw / followup / stop      (thread-safe: AgentRun.enqueue / cancel)
                           ◀───────────  events → gui panels (printed above the input line)
"""

from __future__ import annotations

import asyncio
import threading
import time

from swarm.cli import gui as ui
from swarm.harness import Harness
from swarm.tools import local


class Runner:
    def __init__(self, model: str):
        self.verbose = False
        self.totals = {"prompt": 0, "completion": 0, "reasoning": 0, "cached": 0, "calls": 0}
        self._calls: dict[str, tuple[int, int]] = {}      # tool_call_id -> (index, total) of this step
        self._tool: tuple[str, int, int, float] | None = None
        self._future = None

        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop_main, daemon=True, name="agent-loop").start()
        self.harness = Harness(model, listener=self.on_event)
        self.ce = self.harness.ce
        local.OUTPUT_HOOK = ui.tool_output                 # stream shell output into the live panel
        self.call(self.harness.__aenter__())               # connect MCP servers once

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

    def start(self, prompt: str) -> None:
        """Run a turn in the background; the input line stays open."""
        self._future = asyncio.run_coroutine_threadsafe(self._turn(prompt), self.loop)

    def run(self, prompt: str) -> None:
        """Run a turn and wait for it (piped input)."""
        self.start(prompt)
        self._future.result()

    async def _turn(self, prompt):
        try:
            await self.harness.turn(prompt)
        finally:
            ui.set_status(None)

    def wait(self, timeout: float = 5) -> None:
        if self._future:
            try:
                self._future.result(timeout)
            except Exception:
                pass

    def close(self) -> None:
        try:
            self.call(self.harness.__aexit__(None, None, None), timeout=10)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)

    # ----------------------------------------------------------------- events

    def on_event(self, kind: str, data: dict) -> None:
        handler = getattr(self, f"_on_{kind}", None)
        if handler:
            try:
                handler(data)
            except Exception as exc:          # a drawing bug must never break the agent run
                ui.warn(f"(display error in {kind}: {exc})")

    def _on_outside_changes(self, d):
        first = d["text"].splitlines()[1:]
        names = [line.split(" (")[0].split(":")[0] for line in first if line and not line.startswith(" ")]
        ui.info("changed outside the agent: " + ", ".join(names[:6]) + (" …" if len(names) > 6 else ""))

    def _on_thinking(self, d):
        ui.set_status(f"Thinking… (step {d['step']})")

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
