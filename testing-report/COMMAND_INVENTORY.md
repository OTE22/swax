# Commands

Taken from the code, not from memory: `swarm/cli/app.py` and `vscode/package.json`.

## Slash commands (56)

| Command | What it does |
|---|---|
| `/help` | Show this list |
| `/init` | Scan repo & generate SWAX.md project guide: /init [--force] |
| `/doctor` | 11-point environment, API key, sandbox, rg & MCP health check |
| `/status` | Unified session HUD (model, session, git, sandbox, cost) |
| `/diff` | Show syntax-highlighted git diff: /diff [--staged&#124;--stat&#124;FILE] |
| `/review` | Senior code review on diff: /review [--staged &#124; <base>] |
| `/plan` | Toggle read-only Plan Mode, or /plan <goal> to plan now |
| `/cost` | Tokens, USD spend, cache savings and model rates (also /usage) |
| `/export` | Export chat transcript: /export [--json] [filename] |
| `/steer` | Change course now; skips tools not yet run: /steer <msg> |
| `/btw` | Add info without interrupting: /btw <msg> |
| `/followup` | Run after the final answer: /followup <msg> |
| `/pending` | Show queued steer, btw and follow-up messages |
| `/stop` | Stop the running task (or Ctrl+C) |
| `/model` | The model in use, or switch: /model [<provider>/<id> &#124; default] |
| `/effort` | How hard the model thinks: /effort [off &#124; low &#124; medium &#124; high &#124; ... &#124; default] |
| `/list` | Choose a model: /list [free &#124; paid &#124; plan &#124; local &#124; connected &#124; <provider>] |
| `/provider` | Providers and keys: /provider [connect &#124; list &#124; test &#124; refresh &#124; usage &#124; disconnect ...] |
| `/find` | Search by meaning: /find <words &#124; @file> &#124; setup [folder] &#124; add <file> &#124; on &#124; off &#124; forget |
| `/skills` | Project skills, or /skills <keywords> to search all |
| `/tools` | Local tools and MCP servers (.agent/mcp.json) |
| `/compact` | Shrink the history now: /compact [what to focus on] |
| `/context` | What fills the context window, and the live block |
| `/autopilot` | Guided pipeline: /autopilot [--worktree] [--verify-peers] <goal> |
| `/swarm` | Parallel fan-out: /swarm [--worktree] [--model M] <task1> &#124; <task2> &#124; ... |
| `/merge` | Preview or merge a worker worktree: /merge <agent> [--diff&#124;--squash&#124;--keep] |
| `/board` | Shared Swarm Blackboard: /board [add <title> &#124; post <topic> <note> &#124; clear] |
| `/rewind` | Time-travel checkpoints: /rewind [id &#124; list &#124; diff <id> &#124; save [label]] |
| `/memory` | Saved rules: /memory [list &#124; add [--global] <rule> &#124; forget <idx&#124;text> &#124; path] |
| `/hooks` | Lifecycle hooks (.agent/hooks.json): /hooks [list &#124; reload] |
| `/web` | Live Web Mission Control Cockpit: /web [start [port] &#124; stop &#124; status] |
| `/spawn` | Start a helper agent: /spawn <name> [model] [--worktree] |
| `/agents` | Every agent as a node graph: model, state, folder, network peers |
| `/subagent` | Run a throwaway explorer subagent: /subagent [--keep] [--verify] <question> |
| `/to` | Talk to a helper: /to <name> <task> (or /steer, /btw ...) |
| `/close` | End a helper (its worktree stays): /close <name> |
| `/borrow` | Out of tokens? Use a friend's: /borrow @friend [200k] &#124; status &#124; stop &#124; approve &#124; limit &#124; revoke |
| `/chat` | Talk to a friend by just typing: /chat @name, /chat off to leave |
| `/net` | Swax Network: /net host &#124; invite &#124; join &#124; on <handle> &#124; peers &#124; ask &#124; off |
| `/sandbox` | Sandbox: /sandbox [auto&#124;gvisor&#124;microvm&#124;docker&#124;bubblewrap&#124;seatbelt&#124;os&#124;workspace&#124;off&#124;net&#124;image] |
| `/docker` | Docker: is it running? /docker start starts it and waits |
| `/permissions` | Tool permissions: /permissions default&#124;auto-edit&#124;plan&#124;yolo &#124; allow&#124;deny |
| `/guardrails` | 6-layer AI Guardrails: /guardrails [relaxed&#124;standard&#124;strict&#124;off &#124; audit &#124; test &#124; clear-taint] |
| `/eval` | Eval Harness: /eval [offline [suite] &#124; run <suite> [--models m1,m2] [--baseline FILE]] |
| `/opik` | Local Docker Opik: /opik [status &#124; on [url] &#124; off &#124; sync-evals &#124; pull-failures] |
| `/bench` | Run local speed benchmark (skills cache, rg, glob, repo_map, parallel reads) |
| `/update` | Check or self-update swax: /update [--check &#124; --method git&#124;uv&#124;pipx&#124;npm&#124;pip] |
| `/replay` | Session Replay: /replay [list [--failed] &#124; inspect <id> &#124; run <id> &#124; export-eval <id>] |
| `/mcp` | MCP servers: /mcp [status &#124; add &#124; reconnect &#124; remove &#124; reload] |
| `/sessions` | Saved sessions (~/.swax): /sessions [--all &#124; save [title] &#124; delete <id> &#124; paths] |
| `/resume` | Resume a saved session (picker), or /resume <id&#124;latest> |
| `/todos` | The agent's todo list: done, in progress, still to do |
| `/scratch` | Saved outputs and notes in plan.md (/scratch clear-plan) |
| `/verbose` | Toggle full tool output on screen |
| `/clear` | Forget the conversation and clear the screen |
| `/exit` | Quit (also /quit, Ctrl+D) |

## Command-line options (43)

`--model`, `-V, --version`, `--setup, --login`, `-p, --print`, `--json`, `--max-steps`, `--swarm`, `--headless`, `--acp`, `--web`, `--web-port`, `--root`, `--events`, `--relay`, `--host`, `--port`, `--net`, `--relay-url`, `--tags`, `--senior`, `--discoverable`, `--visibility`, `--sandbox`, `-c, --continue`, `-r, --resume`, `--session`, `--update`, `--check-update`, `--update-method`, `--permissions`, `--guardrails`, `--eval`, `--bench`, `--suite`, `--limit`, `--offline`, `--models`, `--baseline`, `--save-baseline`, `--opik`, `--opik-url`, `--yolo`, `--trust`

## VS Code commands (14)

- `swax.open`: Open Chat
- `swax.newChat`: New Chat
- `swax.history`: Chat History
- `swax.network`: Swax Network
- `swax.openInTab`: Open Chat in an Editor Tab
- `swax.stop`: Stop
- `swax.model`: Choose Model
- `swax.mask`: Turn Data Masking On or Off
- `swax.computer`: Turn Computer Use On or Off
- `swax.add`: Add Files, Pictures, Voice or Video to the Chat
- `swax.find`: Search by Meaning
- `swax.voice`: Speak a Message, or Stop Speaking
- `swax.setup`: Model Providers and API Keys
- `swax.restart`: Restart

## VS Code settings

- `swax.path`
- `swax.permissionMode`
- `swax.maskData`
- `swax.maskWords`
- `swax.promptCache`
- `swax.voiceLanguage`
- `swax.attachSelection`
- `swax.network.connectOnStart`
- `swax.notifications`
