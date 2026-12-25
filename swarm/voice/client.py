"""swax's side of the recorder. The engine is a program of its own (see engine.py), started with the first recording."""

from __future__ import annotations

import atexit
from pathlib import Path
from typing import Any

from swarm.meaning.client import Program, SearchError
from swarm.voice import setup


class VoiceError(Exception):
    pass


class Recorder(Program):
    name, again = "voice recorder", "Download the speech model again"

    def usual(self) -> list[str]:
        model = setup.chosen()
        if not model:
            raise VoiceError("There is no speech model yet")
        return [str(setup.base.python(setup.home())), "-I", str(Path(__file__).with_name("engine.py")), model, str(setup.home() / model)]


program = Recorder()
atexit.register(lambda: program.close())


def _ask(do: str, timeout: float, **request: Any) -> dict[str, Any]:
    try:
        return program.ask(do, timeout, **request)
    except SearchError as exc:                  # what the shared program calls every problem
        raise VoiceError(str(exc)) from None


def record(language: str = "") -> dict[str, Any]:
    """Starts listening. Nothing is written to disk, now or later."""
    return _ask("record", 30, language=language)


def finish(language: str = "") -> dict[str, Any]:
    """{"text", "seconds", "heard"}: `heard` is False when the microphone gave only silence."""
    return _ask("finish", 600, language=language)


def cancel() -> None:
    """Stops listening and forgets what was said. Does not start the engine only to say so."""
    if program.process is not None:
        _ask("cancel", 30)
