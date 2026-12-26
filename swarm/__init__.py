"""SWARM-OF-AGENT: a coding agent on Pydantic AI.

    swarm/harness.py   the model, the Toolbox and ContextEngineering wired into one agent
    swarm/context/     what the model sees: ContextEngineering, scratchpad, skills
    swarm/tools/       what the model can call: local tools, grep/glob, MCP servers
    swarm/cli/         what you see: the app loop, /commands, rendering
"""
import os

# Windows looks for a program in the current folder first: a project with a git.exe in it would have it run instead of Git.
os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"
os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")           # no banner, no daily network version check
os.environ.setdefault("PYDANTIC_AI_NO_VERSION_CHECK", "1")
