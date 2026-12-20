# SWARM-OF-AGENT

A coding agent in the terminal, built on [Pydantic AI](https://ai.pydantic.dev) and free NVIDIA
Nemotron models through OpenRouter.

```
swax                      # nemotron-3.5-super-vl (default), works on the folder you start it in
swax ultra                # nemotron-3-ultra
swax --swarm              # main can spawn helper agents and delegate to them
swax --headless           # no screen: JSON lines in and out, for scripts and other programs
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
  hub.py                runs several headless sessions side by side on one asyncio loop
  bus.py                EventBus (events out) and MessageBus (commands in)
  harness.py            the model, the Toolbox and ContextEngineering wired into one agent
  workspace.py          one session's root folder, scratch folder, output stream, running command
  providers.py          "ultra", "openai:gpt-4.1-mini", "ollama:qwen3:8b" ... -> a model
  context/              what the model SEES
    engineering.py      ContextEngineering: prompt, live block, offload, trim, summary, steering
    scratch.py          .agent/scratch/<session>/: big tool outputs and plan.md (notes)
    todos.py            the plan: write_todos, one list per session
    skills.py           skill discovery and search (.agent/skills, ~/.agents/skills)
  tools/                what the model can CALL
    toolbox.py          local tools + MCP servers (stdio and http, .agent/mcp.json)
    local.py            bash, read_file, write_file, str_replace
    search.py           grep, glob
    agents.py           spawn_agent, message_agent, wait_for_agents ... for a coordinator session
  cli/                  what YOU see
    app.py              input loop and /commands
    runner.py           the terminal as one Hub client: commands in, events → panels
    headless.py         swax --headless: the Hub over JSON lines on stdin/stdout
    gui.py              rich panels, live tool panel, prompt_toolkit input line
tests/                  FunctionModel tests and a tiny MCP server
scripts/install-ego.ps1 installs the ego-browser used by the ego-browser skill
.agent/                 skills/, scratch/ (gitignored), mcp.json (optional)
```

## Headless sessions

The harness never draws anything. A `Hub` runs any number of sessions at once, each with its own
model, provider and folder. The terminal is just one client: it sends commands to the `main`
session and draws its events.

```python
hub = Hub()
await hub.spawn("coder", "ultra", root="E:/proj")
await hub.spawn("scout", "ollama:qwen3:8b", root="E:/proj-copy")
hub.events.subscribe(lambda e: print(e.to_json()))          # every event, tagged with its session
await asyncio.gather(hub.ask("coder", "fix the failing test"),
                     hub.ask("scout", "list the TODOs"))
hub.send("coder", "steer", "use pytest")                    # from any thread; returns a Future
await hub.close()
```

| Bus          | Direction | What travels                                                                 |
|--------------|-----------|------------------------------------------------------------------------------|
| `MessageBus` | in        | `prompt` `steer` `btw` `followup` `stop` `compact` `clear` `model` `close`   |
| `EventBus`   | out       | `turn_start` `thinking` `step` `tool_start` `tool_output` `tool_result` `answer` `done` `error` ... |

Each session's tools, bash, scratch folder and `/stop` stay inside its own `root`. Two sessions on
the same folder will edit the same files, so give parallel coders separate folders or git worktrees.

### Swarm: agents that delegate

With `swax --swarm` (or `"coordinator": true` on a headless spawn) the main session gets five agent
tools and runs the swarm itself:

| tool              | what it does                                                                   |
|-------------------|--------------------------------------------------------------------------------|
| `spawn_agent`     | start a helper (same model unless given one); its own git worktree by default |
| `message_agent`   | give it a task, or steer / btw / followup it; returns at once                  |
| `wait_for_agents` | wait for their turns to end and get their answers                              |
| `list_agents`     | every agent, its model, folder and what it is doing                            |
| `close_agent`     | end a helper; its worktree and branch stay                                     |

A helper never gets these tools, so it can't start more agents (at most 6 in all). A helper with a
worktree works in `<repo>/.agent/worktrees/<name>` on branch `swax/<name>`, started from the last
commit, so parallel coders never touch the same files. Review its work with `git diff main swax/<name>`
and merge it yourself; remove the worktree with `git worktree remove .agent/worktrees/<name>`.

You can drive helpers by hand too: `/spawn <name> [model] [--worktree]`, `/to <name> <task>`
(or `/to <name> /steer <msg>`), `/agents`, `/close <name>`. Helper activity shows as one line per step
under the main agent's panels.

### swax --headless

`swax --headless [model] [--root DIR] [--events kind,kind]` reads one JSON command per line on stdin
and writes one JSON object per line on stdout: events, and a reply to every command. Nothing else is
written to stdout; errors go to stderr. A line that isn't JSON is a prompt to `main`.

```
in   {"id": "1", "kind": "prompt", "text": "fix the failing test"}          "to" defaults to "main"
in   {"id": "2", "kind": "steer", "text": "use pytest"}                     btw followup stop compact clear model close
in   {"id": "3", "kind": "spawn", "name": "scout", "model": "ollama:qwen3:8b", "worktree": true}
in   {"id": "4", "to": "scout", "kind": "prompt", "text": "list the TODOs"}
in   {"id": "5", "kind": "sessions"}        {"kind": "shutdown"}
out  {"type": "event", "session": "main", "kind": "tool_output", "seq": 7, "time": ..., "data": {"line": "..."}}
out  {"type": "reply", "id": "1", "ok": true, "result": "the final answer"}
out  {"type": "reply", "id": "2", "ok": false, "error": "SessionBusy: main is still working on a turn"}
```

A prompt's reply comes when its turn ends. When stdin ends, swax waits for running turns, closes every
session and exits with 0. `swax --headless test` uses an offline fake model, for trying the protocol.

| Model spec                      | Provider     | Needs in `.env`                         |
|---------------------------------|--------------|-----------------------------------------|
| `super-vl`, `ultra`, `nvidia/...` | OpenRouter | `API_KEY` or `OPENROUTER_API_KEY`       |
| `openai:<model>`                | OpenAI       | `OPENAI_API_KEY` (`OPENAI_BASE_URL` optional) |
| `ollama:<model>`                | local Ollama | `OLLAMA_BASE_URL` (default localhost:11434) |
| `compat:<model>`                | any OpenAI-compatible server | `BASE_URL` and `API_KEY` |
| `anthropic:<model>`, `groq:<model>` ... | anything Pydantic AI knows | its key, and `uv add "pydantic-ai-slim[<provider>]"` |
| `test`, `test:<answer>`         | offline fake | nothing                                 |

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
- **Live block**: time, git branch, context use, files changed since read, the todo list, top of `plan.md`. Sent with one request only.
- **Todos**: for tasks with more than 3 steps the model calls `write_todos` with the whole list (exactly one task `in_progress`; two get a retry). The list lives in the session, not the transcript, and is rebuilt into the live block before every request, so compaction can't lose it. The CLI shows a checklist when it changes and the active task in the status line (`/todos` shows it again); headless clients get `todos` events. `plan.md` is for notes and key facts only.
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
