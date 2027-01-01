"""A model that is built when it is first used.

Loading the openai library takes about two seconds. swax shows its prompt first and loads it
in the background (`warm_up`); a turn that starts sooner simply waits for it.
"""

from __future__ import annotations

import sys
import threading
from typing import Any, Callable

from pydantic_ai.models import Model
from pydantic_ai.models.wrapper import WrapperModel


def openai_loaded() -> bool:
    return "pydantic_ai.models.openai" in sys.modules


class LateModel(WrapperModel):
    loan = None                                 # checked by ACP/_choices & status; never force wrapped() build

    def __init__(self, name: str, build: Callable[[], Model]):
        Model.__init__(self)                    # not WrapperModel's: it would ask for the model now
        self._name, self._build = name, build
        self._built: Model | None = None
        self._lock = threading.Lock()

    @property
    def wrapped(self) -> Model:                 # type: ignore[override]
        with self._lock:                        # the background thread and a turn may both ask
            if self._built is None:
                self._built = self._build()
            return self._built

    @property
    def model_name(self) -> str:
        return self._name

    # Pydantic AI enters the model when a session opens, only to look after a connection pool of its own.
    # Ours is shared and passed in (make_model), so there is nothing to look after, and no reason to build it.
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None


def load(model: Any) -> None:
    """Build the model now. Slow the first time: call it from a thread, not from the event loop."""
    if isinstance(model, LateModel):
        model.wrapped


def get_ready(root: Any, sandbox: Any) -> threading.Thread:
    """What the first question needs besides the model, done while the user still writes it: the list of skills, and whether Docker runs."""
    def run() -> None:
        from swarm.context import skills
        for job in (lambda: skills.catalog(root), lambda: sandbox is not None and sandbox._ensure_docker_probed()):
            try:
                job()
            except Exception:
                pass                            # the turn does it again, and tells what is wrong
    thread = threading.Thread(target=run, name="get-ready", daemon=True)
    thread.start()
    return thread


def warm_up(model: Any) -> threading.Thread | None:
    """Build the model in the background. An error is left for the first turn to report."""
    if not isinstance(model, LateModel):
        return None

    def run():
        try:
            load(model)
        except Exception:
            pass
    thread = threading.Thread(target=run, daemon=True, name="model-warm-up")
    thread.start()
    return thread
