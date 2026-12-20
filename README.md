# SWARM-OF-AGENT

A coding agent in the terminal, built on [Pydantic AI](https://ai.pydantic.dev) and free NVIDIA
Nemotron models through OpenRouter.

```
swax                      # nemotron-3.5-super-vl (default), works on the folder you start it in
swax ultra                # nemotron-3-ultra
uv run pytest             # tests, no model calls
```

Install the `swax` command once, from this folder: `uv tool install --editable .`
(editable: it runs this folder's code, so changes apply without reinstalling).
Inside the project, `uv run swax` and `uv run main.py` work too.

Needs a `.env` with `API_KEY=<your OpenRouter key>`. Type `/help` in the app for the commands.

## Layout

```
main.py                 entry point
swarm/
  harness.py            the model, the Toolbox and ContextEngineering wired into one agent
  context/              what the model SEES
    engineering.py      ContextEngineering: prompt, live block, offload, trim, summary, steering
    scratch.py          .agent/scratch/<session>/: big tool outputs and plan.md
    skills.py           skill discovery and search (.agent/skills, ~/.agents/skills)
  tools/                what the model can CALL
    toolbox.py          local tools + MCP servers (stdio and http, .agent/mcp.json)
    local.py            bash, read_file, write_file, str_replace
    search.py           grep, glob
  cli/                  what YOU see
    app.py              input loop and /commands
    runner.py           the agent's asyncio loop in a background thread; events → panels
    gui.py              rich panels, live tool panel, prompt_toolkit input line
tests/                  FunctionModel tests and a tiny MCP server
scripts/install-ego.ps1 installs the ego-browser used by the ego-browser skill
.agent/                 skills/, scratch/ (gitignored), mcp.json (optional)
legacy/                 the first harness, kept for comparison only
```

## While the agent works

| command            | what happens                                                        |
|--------------------|---------------------------------------------------------------------|
| `/steer <msg>`     | tools the model queued but has not run are skipped, then it reads your message |
| `/btw <msg>`       | the model reads it at its next request; nothing is skipped           |
| `/followup <msg>`  | runs as a new prompt after the final answer                         |
| `/compact [focus]` | the history is summarized before the next model request             |
| `/stop`, Ctrl+C    | stops the run; the history stays valid and the next prompt continues it |

## Context engineering

`ContextEngineering` is one Pydantic AI capability. It applies to every tool, local or MCP:

- **Stable system prompt**: rules, scratchpad, project skills. The same text every request, so it can be cached.
- **Live block**: time, git branch, context use, files changed since read, top of `plan.md`. Sent with one request only.
- **Outside changes**: before each request, `git status` and `HEAD` find files someone else changed. The agent's own edits are told apart by modification time. Files the agent has read get an exact diff against the text it saw; other files are named with their +/- counts; a branch switch or pull shows as `HEAD moved`. Each change is reported once, as a note that stays in the history (diffs capped at 40 lines a file, 120 in total).
- **Just-in-time retrieval**: `search_skills`/`read_skill`, `grep`/`glob`.
- **Offload**: tool outputs over 4 KB go to the scratchpad; the history keeps a preview and the path.
- **Trim** at 60% of the budget: old tool outputs become stubs pointing to scratch files.
- **Summary** at 80%, or `/compact`: old messages become one structured summary, and recent steps stay word for word.

`CONTEXT_BUDGET=12000 uv run main.py` makes compaction easy to watch (default 64000).

## MCP servers

`.agent/mcp.json` uses the same shape as Claude Desktop, Claude Code and Cursor:

```json
{"mcpServers": {
  "fs":   {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "."]},
  "docs": {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"}}
}}
```

Each server's tools are prefixed with its name (`fs_read_file`). `/tools` lists them.
