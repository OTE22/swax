# SWARM-OF-AGENT (`swax`)

A coding agent for the terminal and VS Code, built on [Pydantic AI](https://ai.pydantic.dev) — featuring **parallel git-worktree swarms**, **ephemeral subagents**, **built-in `web_search` & `web_fetch`**, **multi-backend execution sandboxing** (gVisor, microVM, Docker, Bubblewrap, Seatbelt, Win32 Job), **4-mode tool permissions**, **6-layer AI Guardrails**, **Eval Harness & Flight-Recorder Session Replay**, **resilient MCP**, **Agent Client Protocol (ACP v1)**, a **Live Web Mission Control Cockpit**, **time-travel checkpoints**, **project memory & lifecycle hooks**, and an **E2EE Proof-of-Peer-Verification (PoPV) developer network**.

- **New here?** [Build an app with swax](docs/getting-started.md): from an empty folder to a finished web app, with most commands on the way.
- **Every command:** [docs/commands.md](docs/commands.md); inside swax, `/help <command>` shows the same. To watch runs in a local [Opik](https://github.com/comet-ml/opik), see `/opik` there. **In VS Code:** [vscode/README.md](vscode/README.md).

```powershell
swax                                                    # interactive CLI (default model super-vl, live token streaming)
swax -p "explain this repo"                             # one-shot mode (like `claude -p`): prints ONLY the clean final answer (no **)
swax -p "now add tests" -c                              # resume latest saved session in one-shot mode (or `-r <id>` / `--session <name>`)
git diff | swax -p "review this diff for bugs"          # pipe stdin directly into `swax -p` (add `--json` for structured JSON)
swax --update                                           # self-update swax to the latest GitHub version (add `--check-update` to check only)
swax --bench                                            # run local speed microbenchmarks (skills cache, rg, glob, repo_map, parallel reads)
swax ultra                                              # nemotron-3-ultra
swax --swarm                                            # coordinator mode: parallel fan-out, worktrees & merge
swax --web                                              # launch Live Web Mission Control and show its link
swax --continue                                         # (-c) resume latest active saved session for this folder
swax --resume <id>                                      # (-r) resume a saved session by index (1, 2...), ID, or title
swax --resume <id> --fork                               # branch a saved session into a new independent chat without editing the original
swax --session <name>                                   # resume a named session if it exists, or start a new one with that ID
swax --sandbox gvisor                                   # auto | mxc | gvisor | microvm | docker | bubblewrap | seatbelt | os | workspace | off
swax --permissions auto-edit                            # default | auto-edit | plan | yolo (or --yolo)
swax --guardrails strict                                # 6-layer AI guardrails: relaxed | standard | strict | off
swax --eval --offline --suite evals                     # run Eval Harness regressions + guardrail red-team CI gate
swax --acp                                              # Agent Client Protocol (v1) JSON-RPC 2.0 server (Zed, IDEs)
swax --headless                                         # JSON lines on stdin/stdout for scripts & orchestrators
swax --relay --port 8765                                # run a Swax Network Relay server
swax --net alice --senior --discoverable --tags python  # join the Swax Peer Network on startup
uv run pytest                                           # run the offline test suite (about 2,200 tests, zero LLM calls)
```

---

## Global Installation (Any CLI, Any OS)

Install `swax` globally so it works from **any folder on any machine** (just like `claude`). It needs **Python 3.11+**, and `uv` downloads a suitable Python by itself. Nothing depends on where swax is installed: each machine keeps its own settings in `~/.swax/` (override the location with `SWAX_HOME`), and each project is simply the folder you run `swax` in. Check the installed version with `swax --version`.

**Option 1 — `npm` (Node.js ≥ 18):**
```powershell
npm install -g @ote22/swax
```
On install it sets up swax's own Python environment with `uv` (or with a system Python 3.11+ if `uv` is missing). Update later with `npm install -g @ote22/swax@latest` or `/update`. To install the latest commit from GitHub instead: `npm install -g github:OTE22/swax`.

**Option 2 — `uv` or `pipx` (Recommended Python CLI install):**
```powershell
uv tool install git+https://github.com/OTE22/swax.git
# or:
pipx install git+https://github.com/OTE22/swax.git
```

**Option 3 — One-line OS installers:**
```powershell
# Windows (PowerShell):
irm https://raw.githubusercontent.com/OTE22/swax/main/scripts/install.ps1 | iex
```
```bash
# macOS / Linux:
curl -fsSL https://raw.githubusercontent.com/OTE22/swax/main/scripts/install.sh | bash
```

**Option 4 — Editable install from a local clone:**
```powershell
uv sync
uv tool install --editable .
```

### Choosing Models & Adding API Keys (OpenCode-Style Pickers)

Both run as searchable inline pickers: type to filter, `↑/↓` to move, `Enter` to choose, `Esc` to cancel.

- **`/list`** (alias `/models`): the models of your providers as they list them themselves, every OpenRouter model, and those on this computer, with class (free, paid, plan, local), price, context and abilities as far as the provider says so. `Tab` switches between **All · Free · Paid · Plan · Local · Connected**. `/list free` or `/list groq` opens a part of it. You can also type a model id that isn't listed and press Enter.
- **`/model`** shows the full name of the model in use and its provider. `/model openrouter/openai/gpt-4.1`, `/model local/qwen`, `/model ultra` or `/model default` switches.
- **`/provider`** shows every provider and its status. `/provider connect` (also `/connect`, `/login`, `/setup`, `/auth`, and `swax --setup` from the shell) asks for the key, tests it, and lets you choose a model. `test`, `refresh`, `usage`, `disable`, `enable` and `disconnect` do what they say. A provider is shown as connected only after a real test.
- Providers: OpenRouter, OpenAI, Anthropic, Google Gemini, Groq, Mistral, DeepSeek, Z.ai, OpenCode Zen and Go, NVIDIA NIM, Cerebras, Together, Fireworks, SiliconFlow, Ollama, LM Studio, vLLM, llama.cpp, Jan, KoboldCpp, GPT4All, and any other server that talks like OpenAI.
- If a model you choose has no key yet, swax asks for one first. On a fresh install, it asks at the start.
- Keys are kept in the computer's own key store (Windows Credential Manager, Mac Keychain, Linux Secret Service), not in a file, and are never shown. Keys that an older swax wrote into `~/.swax/auth.json` are moved there. Your chosen model becomes the default in `~/.swax/config.json`, so `swax` works from every folder without a `.env` file.

You can also use environment variables or `.env` files. Real environment variables win over both files, and keys from any of them override saved keys:
1. the project's `.env`, the nearest one from the folder you run `swax` in, searching upward;
2. `~/.swax/.env`, machine-wide settings used in every folder.


| Model spec | Provider | Required env var |
|---|---|---|
| `super-vl`, `ultra`, `nvidia/...` | OpenRouter | `API_KEY` or `OPENROUTER_API_KEY` |
| `openai:<model>` | OpenAI | `OPENAI_API_KEY` (`OPENAI_BASE_URL` optional) |
| `ollama:<model>` | Ollama on this computer, or on another one with `/provider connect ollama` | `OLLAMA_BASE_URL` (default `http://localhost:11434`) |
| `compat:<model>` | OpenAI-compatible | `BASE_URL` and `API_KEY` |
| `anthropic:`, `google:`, `groq:`, `mistral:`, `deepseek:`, `zai:`, `cerebras:`, `together:`, `fireworks:`, `siliconflow:`, `nvidia:` | The provider itself | Its key, for example `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `NVIDIA_API_KEY` |
| `opencode:<model>`, `opencode-go:<model>` | OpenCode Zen, OpenCode Go | `OPENCODE_API_KEY` |
| `lmstudio:<model>`, `vllm:<model>` | On this computer | `LMSTUDIO_BASE_URL`, `VLLM_BASE_URL` |
| `test`, `test:<answer>` | Offline fake model | None |

**Optional speed & search env vars:**
- `FAST_MODEL=<spec>` (or `SWAX_AUTO_FAST=1`): automatically routes `explore` subagents and `/compact` summarization to a fast/mini model tier (e.g., `gpt-4.1` → `gpt-4.1-mini`, `claude-sonnet` → `claude-haiku-4-5`, `ultra` → `super-vl`).
- `SWAX_SUBAGENT_MODEL=<spec>`: override model specifically for ephemeral subagents.
- `SWAX_PROMPT_CACHE=5m` or `1h`: asks the provider to keep the prompt that long, where it offers a choice (Claude, some OpenAI and OpenRouter models). Unset, swax asks for nothing. Costs count the higher price of writing to a cache.
- `INCLUDE_HOME_SKILLS=0`: leave out the skills of Claude Code, Codex and others on this computer; yours, the project's and those of swax stay.
- **Skills work as in Claude Code — engineered for minimal token overhead.** 82 come with swax (Python, FastAPI, Django, React, Vue, Go, Rust, Java, databases, Docker, Kubernetes, tests, CI, web research, web app design, web performance, API security, pen tests of your own app, PDF and more), in the terminal and in VS Code. When one fits your task, swax tells the model its name; the text is only loaded when it is used. Or start one yourself: `/docker-patterns write a compose file`.
  - **4-tier precedence (first wins):** (1) **Hot personal** `~/.swax/skills/<name>/SKILL.md` → (2) **Project** `.agent/skills` / `.claude/skills` / `.codex/skills` → (3) **Cold library** `~/.agents/skills`, `~/.claude/skills`, `~/.codex/skills` → (4) **Bundled** `swarm/bundled_skills`.
  - **Token-efficiency best practices (audit anytime with `/skills audit`):**
    1. Keep **Hot** `~/.swax/skills/` to **≤ 5–10 daily-driver skills** (listed in every call, capped at 1% of window / ~2,000 tokens). Keep larger or specialized libraries in **Cold** `~/.agents/skills/` (**0 tokens upfront** — still 100% searchable via `search_skills` / `/skills <words>` and auto-suggested).
    2. Keep each `SKILL.md` **≤ 150 lines / ≤ 4 KB** and put long reference tables in `${CLAUDE_SKILL_DIR}/references/*.md` (progressive disclosure).
    3. Use **`context: fork`** (+ `model: fast` + `allowed-tools:`) on heavy audit/review/research skills so tool noise stays in a throwaway subagent and only a concise summary returns to your main chat.
    4. Use **`paths: ["*.sql", ...]`** (0 tokens until touching matching files) or **`disable-model-invocation: true`** (0 model-prompt tokens, manual `/name` only) and `` !`cmd` `` pre-injection to avoid extra round-trips.
  - `/skills` lists, `/skills <words>` searches, `/skills audit` reports upfront tokens & oversized files, `/skills new <name> [--project] [--fork] [--manual] [--agent A] [--model M] [--tools t1,t2] [--paths globs] <desc>` scaffolds a lean skill, `/skills add <name> [--project]` copies one to customize, `/skills off <name>` (or `off shipped`) disables it.
  - All but two were written by others under MIT and Apache-2.0: see [swarm/bundled_skills/THIRD_PARTY.md](swarm/bundled_skills/THIRD_PARTY.md).
- **Every file swax writes is laid out and checked before anything is run**, with language servers (LSP) for about 30 languages. In VS Code the editor's own servers and formatters do it; in the terminal those that are on this computer, or the language's own formatter and syntax check. `/lsp` shows them, `/lsp install typescript` gets one into `~/.swax/servers`.
  - The style is the project's: its `.editorconfig`, its formatter settings, its other files. Of a file that was there only the changed lines are touched.
  - A run that can only fail, because a changed file still has a syntax error or does not compile, is held back once, with the errors. `SWAX_LSP=off` turns all of it off. swax never starts a server that lies in the project.
- `TAVILY_API_KEY` / `BRAVE_API_KEY` / `EXA_API_KEY`: makes `web_search` reliable. Without a key it uses DuckDuckGo, which often refuses programs; swax then says so, and in VS Code it asks "Search in your browser instead?". All three have free plans; put the key in `~/.swax/.env`.

---

## Repository Layout

```text
main.py                        Entry point
package.json / bin/swax.js     Global npm CLI wrapper (`npm install -g @ote22/swax`)
scripts/                       install.ps1, install.sh, npm-postinstall.js
.github/workflows/ci.yml       GitHub Actions CI (pytest + offline Eval Harness, Linux/Windows/macOS × Python 3.11/3.14)
.github/workflows/publish-npm.yml  Publishes @ote22/swax to npm on v* tags
swarm/
  hub.py                       Multi-session asyncio Hub, parallel `run_swarm`, git worktree diff/merge
  bus.py                       Thread-safe EventBus (monotonic seq ordering) & MessageBus (per-session mailboxes)
  harness.py                   Model + Toolbox + ContextEngineering + Guardrails + Hooks + Live Streaming + Vision
  workspace.py                 Per-session root folder, scratch dir, sandbox, foreground/background procs
  paths.py                     Global system-PC home (~/.swax, ~/.agent, ~/.skills) usable from any folder
  sessions.py                  Persistent cross-folder sessions (~/.swax/sessions/) with ModelMessage + Todo replay
  shared_files.py              Several swax windows in one folder: one writes at a time, and who changed what
  checkpoints.py               Time-travel filesystem + history snapshots (~/.swax/checkpoints/) & /rewind
  hooks.py                     Lifecycle hooks engine (.agent/hooks.json & ~/.swax/hooks.json)
  costs.py                     Live USD spend & prompt-cache savings estimator for /cost
  bench.py                     Built-in local speed benchmark (`swax --bench` / `/bench`)
  updater.py                   Self-updater (`/update`, `swax --update`, `--check-update`) for git/uv/pipx/npm/pip
  providers.py                 Model spec resolver, pooled HTTP keep-alive/HTTP2 client & fast-model tier router
  effort.py                    How hard a model thinks (`/effort`): the levels each model has, the user's choice, the request settings
  context/
    engineering.py             ContextEngineering: cache-stable prompt, parallel read-batch / steer-safe write lock,
                               <live_context>, offload, trim, summary, steering
    memory.py                  Auto-loads SWAX.md / AGENTS.md / CLAUDE.md + durable ~/.swax/memory/ rules
    edits.py                   Each edit: laid out, checked by language servers, and a run that can only fail held back once
    vision.py                  Multimodal @image.png attachment loader (BinaryContent)
    documents.py               The text of Word, Excel, PowerPoint, PDF and SQLite files, for attachments and read_file
    scratch.py                 Universal tool output capping + scratchpad offload + plan.md
    todos.py                   Session TodoList (write_todos)
    skills.py                  Fast zero-YAML parser + persistent mtime disk cache (~/.swax/cache/skills_index.json)
  tools/
    toolbox.py                 27 built-in local tools + dynamic MCPManager registry
    local.py                   Shell (bash/powershell/background + Win32 Job kill), safe file ops, env_check
    git_http.py                git_status, git_diff, git_log, http_request
    lsp.py                     Language servers and formatters for about 30 languages, from this computer, never from the project
    browser.py                 `open_page`: tries a page of the project in a hidden Chrome or Edge
    web_tools.py               Built-in `web_search` (DuckDuckGo / Tavily / Brave / Exa) & `web_fetch` (SSRF-guarded)
    search.py                  Native ripgrep (`rg`) + `os.scandir` accelerated `grep` and `glob`
    repo_map.py                AST/symbol repo map with persistent mtime disk cache (~/.swax/cache/repo_map.json)
    mcp_client.py              Resilient MCPManager (fault isolation, timeouts, reconnect, live add/remove/reload)
    subagent.py                Ephemeral `task(description, mode="explore"|"verify")` subagents (MAX_TURNS=12, 6x parallel reads)
    agents.py                  Coordinator tools (swarm_run, merge_agent, spawn_agent, message_agent, wait_for_agents) + send_message
    computer.py                The Computer button of the VS Code extension: look, click, type, press, scroll and open in the user's
                               apps, one by one or several steps in one call, with a question for every new app and every risky step
    ask.py                     ask_user: the model asks, the user clicks an answer or writes one
    computer_apps.py           The programs it never touches, and those it asks about at every step
    screens.py                 How a step goes on every system: check the target again, type letter by letter, read back,
                               give way to a user who types
    windows_ui.py, mac_ui.py, linux_ui.py    What only that system can do (UI Automation, AXUIElement, AT-SPI)
    swarm_board.py             Shared thread-safe Swarm Blackboard & atomic task queue
  meaning/                     Search by meaning (`/find`): text, code, chats, pictures, sound and video in one space
    setup.py                   The optional download: Google's EmbeddingGemma 2 (Apache 2.0) and its own small Python environment
    engine.py                  A program of its own on ONNX Runtime: prepares every kind of file, keeps an index per project
    client.py                  Which files belong to a project, what the user added, and the tool `search_meaning`
  voice/                       Speaking a message in the VS Code extension: a recorder and a speech model, both on this computer
  security/
    sandbox.py                 Zero-probe lazy startup + gVisor, microVM (Kata/Firecracker/Lima/Multipass/WSL2),
                               Docker, Bubblewrap, Seatbelt, Win32 Job
    permissions.py             4-mode permission engine (default, auto-edit, plan, yolo), dangerous-cmd & secret checks
    apps.py                    Authorized Apps allowlist (desktop, web domains, MCP) + cross-platform smart OS discovery
    guardrails.py              6-layer AI Guardrails (injection quarantine, DLP/secrets, SSRF, exfil, loop/budget, audit log)
    masking.py                 Personal data becomes placeholders on the way to the model, and real values again on the way back
    said.py, people.py         Personal data in ordinary sentences ("my name is ... and my id is ..."), and the word lists for it
    mask_view.py               What masking did, for the user's own screen: messages, CSV files and SQLite databases, real and masked
  evals/
    replay.py                  Flight-recorder session traces (`~/.swax/replays/`), deterministic replay, fork & export-eval
    runner.py                  Eval Harness runner, deterministic graders, baseline regression diffing & JSON reports
    harbor.py                  Harbor tasks (Skill2Env) as a suite: one Docker container per task, swax's tools act inside it
    suites/                    Built-in suites (core_regression, guardrail_redteam, hard_coding_benchmark), shipped in the
                               package. A project's own `evals/` folder is used instead when it exists, after your yes (or `--trust`): cases run commands.
  net/
    identity.py                Ed25519 signing, X25519+ChaCha20Poly1305 E2EE, secret redaction, shared skills
    social.py                  Friends store (TOFU key pinning, blocking), ReplayGuard, AuditLog, reciprocity, Web-of-Trust & PoPV crypto
    ws.py                      Stdlib-only asyncio RFC 6455 WebSocket client/server (ws:// and wss://)
    relay.py                   swax --relay: visibility rules, greet/verify routing, rate limiting, E2EE offline inbox
    node.py                    SwaxNode: 3-Gate Total Confirm, read-only consultant/verifier sandboxes, Multi-Swax Council & PoPV
  cli/
    app.py                     Interactive CLI loop, flags, and all /commands (with `/<cmd> --describe` support)
    docs.py                    Detailed `--describe` / `--help` manuals and examples for every slash command
    oneshot.py                 `swax -p` one-shot mode: plain final answer only (strips `**`), stdin pipe & `--json`
    runner.py                  Terminal Hub client: live token streaming, USD cost totals, sessions, checkpoints, web cockpit
    gui.py                     Rich terminal cockpit, live streaming, tool cards, node topology, HUD pills, prompt_toolkit
    questions.py               Permissions, questions of the model, friend requests & Total Confirm, answered in the input line
    web.py                     swax --web: Live Web Mission Control Cockpit (HTTP + SSE)
    acp.py                     swax --acp: Agent Client Protocol v1 JSON-RPC 2.0 server with live chunk streaming
    headless.py                swax --headless: JSONL automation API over EventBus & MessageBus
tests/                         Offline tests, about 2,200 in 110 files
vscode/                        The VS Code extension and its own tests
docs/                          getting-started.md (walk-through), commands.md (every command, written by scripts/make_command_docs.py)
```

---

## Speed & Performance Engine

`swax` is engineered to minimize cold start, search latency, tool round-trips, and Time-To-First-Token (TTFT):

- **0.01 ms lazy sandbox startup:** Defers `docker info` and PATH binary probing until the first shell command or `/sandbox` call.
- **Persistent mtime-keyed disk caches:** Both the skill catalog (`~/.swax/cache/skills_index.json`, with a fast zero-YAML frontmatter parser) and AST `repo_map` (`~/.swax/cache/repo_map.json`) skip unchanged files across restarts.
- **Native ripgrep (`rg`) + `os.scandir`:** `grep` auto-uses `rg` when installed (10×–50× faster) and falls back cleanly to `os.scandir`-accelerated Python; `glob` uses `os.scandir` to eliminate redundant Windows `stat()` calls.
- **Parallel read-batch tools on `main` (up to 6×):** Read-only tools (`read_file`, `grep`, `glob`, `list_dir`, `file_info`, `git_*`, `repo_map`, `web_search`, `web_fetch`, etc.) run concurrently in parallel while mutating/shell tools serialize behind a per-loop write lock so `/steer` interruption stays 100% deterministic.
- **Live token-by-token streaming:** Both the interactive terminal and `swax --acp` stream tokens as they arrive from the model.
- **Pooled HTTP keep-alive/HTTP2 + Fast-Model Tier Routing:** Reuses warm TCP/TLS connections across turns and routes `explore` subagents + `/compact` summarization to `FAST_MODEL` when configured.
- **Built-in profiler:** Run `swax --bench` (or `/bench` inside the CLI) to measure real millisecond latencies on your workspace.

---

## Core Features & Commands

> Tip: Append `--describe` (or `--help` / `-h`) to **any** slash command inside `swax` (e.g., `/init --describe`, `/doctor --describe`, `/review --describe`, `/plan --describe`, `/net --describe`, `/guardrails --describe`, `/eval --describe`, `/bench --describe`, `/update --describe`) for full usage, flags, and examples.

### 0. Everyday Coding Workflow Commands (Claude Code & Codex Parity)
| Command | Purpose |
|---|---|
| `/init [--force]` | Auto-scans the repo and generates a tailored `SWAX.md` project memory guide |
| `/pr [<base>]` | Drafts the summary of a pull request from the branch. It sends nothing |
| `/bg <task>` | Does a task beside your chat, in its own copy of the project. `/bg list`, then `/merge` |
| `/workflows new <name> …` | Your own `/command` from a text. `/workflows` lists all |
| `/artifact` | Pages, diagrams and check lists with versions, shown live in the browser |
| `/docker` | Is Docker running? `/docker start` starts it and waits (swax never starts it without asking) |
| `/doctor` | Health check (Python, key of the chosen model, settings files, git, `rg`, terminals, `~/.swax`, caches, sandbox, permissions, guardrails, MCP) |
| `/status` | Unified session HUD (model, fast tier, session ID, git branch, sandbox, permissions, MCP, net, context, cost) |
| `/diff [--staged\|--stat\|FILE]` | Syntax-highlighted `git status` + `git diff` with zero LLM token usage |
| `/review [--staged\|<base>]` | Automated senior-engineer code review (Critical/High/Medium/Low + `file:line`) |
| `/plan [on\|off\|<goal>]` | Toggles read-only Plan Mode (or plans `<goal>` immediately without modifying files) |
| `/cost` | Dedicated USD spend, daily ledger, prompt-cache & router savings, per-1M model rates, and context utilization |
| `/budget [turn\|session\|daily <$amt\|off>]` | Hard USD & token spending caps + daily UTC ledger that pauses cleanly before overspending |
| `/route [auto\|eco\|off\|fast <model>\|test <prompt>]` | Smart Cost Cascade Router: starts routine turns on a fast/cheap/free model and auto-escalates mid-turn on failures |
| `/borrow @friend [200k]` | Out of tokens? Run on a friend's account, with their approval (see section 9) |
| `/export [--json] [file]` | Exports the current conversation & todos to clean Markdown or JSON |

### 1. One-Shot Print Mode (`swax -p`) & Full Session Management
- Prints **only** the clean final answer in plain text (automatically strips raw Markdown bold `**`, suppresses intermediate tool-step narration and stray warnings), and supports persistent session resume & branching (`-c`, `-r <id>`, `--fork`, `--session <name>`):
  ```powershell
  swax -p "what port does the web cockpit use?"
  swax -p "design the auth module" --session auth-work
  swax -p "now write pytest tests for it" -c              # resumes the latest active (non-archived) session
  swax -p "add rate limiting" -r auth-work --json         # resumes named session + returns session_id in JSON
  swax -p "try it with Redis" -r auth-work --fork         # goes on in a new branch; auth-work stays as it is
  git diff | swax -p "review this diff for security bugs"
  ```
- **Session Branching, Full-Text Search, Pinning, Archiving & Tagging (`/fork` & `/sessions`):**
  ```text
  /fork [title] [--at N] [--from <id>]             # branch at any turn N (tool-call safe); original stays untouched
  /sessions search <query> [--all] [--archived]    # multi-term AND search across titles, messages & tool outputs (skips base64)
  /sessions pin <id>  |  /sessions unpin <id>      # pinned chats sort first (while `latest` / `-c` still picks newest updated)
  /sessions archive <id> | unarchive <id>          # hide from default list & `latest` without deleting; `--archived` shows them
  /sessions tag <id> auth urgent | untag <id> ...  # filter anytime with `/sessions --tag auth [--all]`
  /sessions title <id> New Title                   # rename a saved session without touching updated_at or messages
  ```
- **Self-Update (`/update` / `swax --update`):**
  ```powershell
  swax --check-update            # check commits behind OTE22/swax@main
  swax --update                  # auto-detects git / uv / pipx / npm / pip and upgrades
  ```
  Inside the CLI: `/update --check`, `/update`, or `/update --method npm`.

### 2. Live Steering (While the Agent Works)
| Command | Behavior |
|---|---|
| `/steer <msg>` | Skips queued unexecuted tools and redirects the agent immediately |
| `/btw <msg>` | Injects extra context at the next step without skipping current tools |
| `/followup <msg>` | Queues a follow-up prompt to run automatically when the turn finishes |
| `/pending` | Shows queued steer, btw, and follow-up messages |
| `/stop` / `Ctrl+C` | Stops the active turn, subagent, and foreground shell cleanly |

### 2b. It tries what it built (`open_page`)
- `open_page(url, steps, width)` opens a page of your project in the Chrome, Edge, Chromium or Brave you already have, without a window and with an empty profile that is thrown away. It clicks and types with real input, and reports what the page shows, errors, failed requests, buttons that do nothing, buttons that something covers, and pages that scroll sideways. A picture is kept in `.agent/scratch`. Only `localhost` and `.html` files of the project; nothing is downloaded, `SWAX_BROWSER` names another browser.
- With the `ego-browser` skill swax works in your own ego lite browser. On Windows it makes sure that there is a window you can watch before it starts: without one, ego lite would work hidden in the background. The model gets the whole guide of ego-browser together with the skill, and is told when a script wastes time.
- It says why a form was not sent (which field, and what the browser asks for), names text that comes out garbled because the page does not name its encoding, and of two fields with the same name it takes the one in the open dialog.
- **A model that does not answer does not hold you up:** choose another one while swax waits, and the new one takes over the running task at once.
- Before swax says that it is finished, it is asked once to try what it changed: pages with `open_page`, other code with its tests or by running it. It can say that this was not possible, and then has to tell you.
- It is also asked when its last tests still fail, when points of its plan are open, and when it changed the code behind an app with pages without opening one.
- Then the change gets a **second look**: a fresh helper that has only your words and the change reads it, tries it, and looks for a wish that was left out, the same mistake in the function next to it, and cases nobody thought of. What it finds, swax checks and repairs before it answers. This costs some tokens and time in each turn that changes code; `SWAX_REVIEW=off` turns it off. Outside of full access the helper only reads, so it never adds questions about commands.
- **You see what the tests really said.** The line under the answer (`Tests: 1 failed, 11 passed`) comes from swax, not from the model. `Tests: not run` means just that. In `swax -p --json` it is `tests`.
- **It notices when it goes in circles.** After 3 changes with the same tests still failing it has to make a new plan, after 6 it asks you, and after 9 it pauses when nobody is there to ask.
- **A plan says how each step is checked**, and an open step can't leave it without a reason that you see.
- **Nothing is sent twice after a crash.** Before a push, a deploy, a mail or another step that reaches out of the folder, swax writes down what it is about to do. If it is cut off there, the next swax in this folder tells you, and looks whether it happened before it does it again.
- **One spending cap for the whole message.** What helpers spend counts towards the cap of the message they work for.
- How good the second look is can be measured: `/eval run reviewer` shows a model 20 changes with a known answer.
- **Your own files are safe from "clean this up".** Before the first command of a turn swax notes what lies in the folder, and copies papers, lists, notes and data that git does not have to `.agent/scratch`. If one of them is gone afterwards, swax is told at once and has to bring it back or tell you.
- **Older tests are not bent.** If a line that an older test expected is gone, swax has to show that you asked for that. If not, it puts everything back and asks you which of the two holds.

### 3. Built-in Web Search & Fetch (`web_search`, `web_fetch`)
- Zero-config `web_search` uses DuckDuckGo HTML out of the box and automatically upgrades to **Tavily**, **Brave**, or **Exa** when their API key is set in `.env`.
- `web_fetch` strips HTML/scripts/styles to clean text, enforces `SSRFGuard` (blocks cloud metadata and link-local addresses, also behind a name or a redirect; your own `localhost` stays reachable), and routes output through indirect prompt-injection quarantine.

### Search by Meaning (`/find`, `search_meaning`)
- Optional: `/find setup` downloads Google's EmbeddingGemma 2 (about 600 MB; `/find setup E:\models` puts it on another drive). swax asks once at the first start. A download that was cut off goes on where it stopped.
- `/find where is a lost connection opened again` searches code, texts, earlier chats, pictures, sound and video by what they are about, in any language; `/find @voice.m4a` looks for what a recording is about. Words and meaning are searched together, and the kind with the nearest result comes first.
- The agent gets the tool `search_meaning` while the search is on. For exact names it keeps using `grep`.
- Everything runs on this computer. Files that git ignores, keys and passwords are never read.
- The first reading takes time and goes on in the background: on a laptop without a graphics card about half an hour for 160 code files, 6 seconds for a picture. After that a search takes a fraction of a second, and only changes are read.

### 4. Ephemeral Subagents (`task` & `/subagent`)
- **Automatic delegation:** The lead LLM automatically delegates multi-file searches (`mode="explore"`, strictly read-only, 6× parallel reads) or noisy test suites (`mode="verify"`, adds sandboxed shell) to a throwaway subagent (`MAX_TURNS=12`, wall-clock timeout, report cap, inherited sandbox, permissions & guardrails) — aided by automatic `<live_context>` nudges at ≥ 45% context usage or ≥ 3 consecutive read/search steps.
- **Manual usage:**
  ```text
  /subagent where is authentication handled?
  /subagent --verify run pytest tests/test_auth.py and report failures
  /subagent --keep --model ollama:qwen3:8b map the API routes
  ```

### 5. Parallel Swarm, Git Worktrees, Safe Merge & Shared Blackboard
- **One-shot parallel fan-out:**
  ```text
  /swarm audit auth | check performance | summarize API routes
  /swarm --worktree api: add /health endpoint | tests: write health tests
  ```
  In `swax --swarm` mode, the coordinator LLM gets `swarm_run`, `merge_agent`, `spawn_agent`, `message_agent`, `wait_for_agents`, `list_agents`, and `close_agent` (up to `MAX_AGENTS = 10` sessions).
- **Safe worktree diff & merge:**
  ```text
  /merge api --diff             # preview commits, dirty edits & unified diff
  /merge api                    # auto-commit dirty edits, merge swax/api, clean up worktree & branch
  /merge tests --squash --keep  # squash-merge while keeping the branch
  ```
  Merge conflicts abort cleanly (`git merge --abort`) without leaving the main checkout broken.
- **Shared Swarm Blackboard (`Hub.board`):**
  Every non-sandboxed agent has `board_read`, `board_add_task`, `board_claim_task` (atomic — prevents duplicate work), `board_complete_task`, and `board_post_finding`.
  ```text
  /board
  /board add Audit OAuth callbacks
  /board post api-contract GET /v2/health returns {status: 'ok'}
  /board clear
  ```
- **Agent teams (`/team`):** teammates with a part of their own, a shared list of tasks that can wait for each other, and plans that you approve. With a role, a teammate starts at once:
  ```text
  /team create docs
  /team task Write the guide for volunteers
  /team spawn writer --plan Own the guide      # may only read until you agree
  /team mail                                   # its plan; then /team approve P-1a2b3c
  /team shutdown writer all done
  /team cleanup
  ```
- **Several swax windows on one computer:** `/rename desk` names this one, `/peers` lists the others, `/peers send desk <message>` writes to it. `/agents` and `/view` show every agent and what it does.
- **Guided `/autopilot`:**
  ```text
  /autopilot --worktree --verify-peers Build rate-limited /v2/upload endpoint with full tests
  ```

### 6. Execution Sandboxing, 4-Mode Permissions & 6-Layer AI Guardrails

**Folders from other people.** A project can bring its own hooks, MCP servers, permission rules, guardrails, sandbox programs, server addresses in `.env`, and git settings that start a program (`core.fsmonitor`, a filter, a diff tool). swax uses them only after you say yes, and asks again when they change. Without a yes it works as usual, only without them (and without git, if it is the git settings); deny rules always count. `swax --trust` says yes for one run, `SWAX_TRUST=1` does it for CI.
- **Sandbox backends (`--sandbox` / `/sandbox`):**
  Probes workspace-local binaries (`<root>/.agent/bin`, `<root>/bin`, `<root>/tools`, `<root>`), `~/.swax/bin`, and system `PATH`:
  - `auto` (default): `gvisor` or `microvm` (Kata / `SWAX_MICROVM_CMD`) if you set one up → `docker` if you chose an image (`SWAX_DOCKER_IMAGE` or `/sandbox image`) → OS native (`seatbelt` on macOS, `bubblewrap` → `firejail` → `unshare` on Linux, `win-job` on Windows) → `workspace`.
  - Explicit modes: `gvisor`, `microvm` (Kata, Lima, Multipass, Firecracker, Cloud Hypervisor, WSL2), `docker`, `bubblewrap` (`bwrap`), `seatbelt` (`sandbox-exec`), `mxc`, `os`, `workspace`, `off`.
  - `mxc` (Windows 11, not the default): Windows keeps commands and tests inside the project, without Docker or administrator rights. They can change only the project and read only it and your programs; the network is off. `/sandbox mxc` downloads it from Microsoft once (43 MB, its checksum is fixed in swax). A command that needs the network or your git sign-in is asked about; with full access it runs, and swax says so. `/sandbox folder <path> [write]` allows one more folder. Limits: Git Bash can't start in it, `.git/hooks` and `.git/config` can't be changed, and Microsoft gets basic diagnostics that can't be turned off.
  - Your own microVM: `SWAX_MICROVM_CMD="my-vm --share {root} -- sh -c {cmd}"`. `{cmd}` is the whole command as one argument, so a shell inside must read it.
  - Scrubs secret env vars (`API_KEY`, `SECRET`, `TOKEN`, `PASSWORD`, `PRIVATE_KEY`, etc.) and blocks the network by default where the backend can (containers, `bubblewrap`, `firejail`, `unshare`, `seatbelt`; not `win-job` or `workspace`) (`/sandbox net on|off`, `/sandbox image <name>`).
  - A server started in a container with `/sandbox net on` can be reached at `127.0.0.1` on the ports its command names, only from this computer.
- **Permissions (`--permissions` / `/permissions`):**
  - `default`, `auto-edit`, `plan` (read-only), `yolo` (full access: asks nothing, except your own always-ask rules, before a command deletes the git history (`.git`, or the whole project with it), and, in VS Code, before it sends, deletes or pays in an app).
  - swax asks above the input line: `y` once, `a` until swax closes, `s` always in this project, `n` no. It opens no windows. In a `/chat` with a friend, put a `/` in front.
  - Persistent rules merge global `~/.swax/permissions.json` + project `.agent/permissions.json` (`/perm allow bash:pytest*`, `/perm deny bash:rm*`).
- **Authorized Apps & Smart Discovery (`/apps`):**
  - Pre-authorize external desktop apps, web app domains, and MCP connectors by role (`mail`, `spreadsheet`, `docs`, `chat`, or any custom role) with per-app `read`, `write`, and `send/delete` policies stored only in `~/.swax/apps.json` (never in project folders).
  - **Smart local discovery (`/apps wizard`, `/apps suggest`):** Checks OS default handlers (Windows `HKCU`, macOS LaunchServices, Linux `xdg-mime`), currently running work apps, and configured MCP servers locally — nothing is uploaded, nothing is pre-authorized without your explicit selection.
  - **Strict allowlist privacy:** Adding your first app activates `strict` mode automatically so `swax` never guesses which app to open, hides all unauthorized open windows, and enforces per-app read-only / draft-only locks even in `yolo` mode. Risky actions (Send, Delete, Pay, Sign-in) can only be `ask` or `block`, and terminals, code editors, password managers, and OS security dialogs remain permanently off-limits.
  - Test any target anytime with `/apps check <app-or-url>` or manage visually in VS Code via the shield icon or `/apps`.
- **6-Layer AI Guardrails (`--guardrails` / `/guardrails`):**
  - Profiles: `relaxed`, `standard` (default), `strict`, `off`.
  - **Layer 1:** Indirect prompt-injection detection & taint quarantine on untrusted tool outputs (`web_search`, `web_fetch`, `http_request`, MCP tools, files).
  - **Layer 2:** Outbound & inbound DLP / secret redaction (API keys, private keys, JWTs, cloud creds).
  - **Layer 3:** `SSRFGuard` blocking cloud metadata and link-local addresses (`169.254.169.254`) for `web_fetch` and `http_request`. `allow_domains`, `deny_domains` and `ssrf_block_private_ips` (for localhost and private networks, off by default) in `~/.swax/guardrails.json` also count for every redirect.
  - **Layer 4:** Data-exfiltration & taint-escalation blocking (blocks shell/HTTP exfiltration after tainted input in `strict` mode).
  - **Layer 5:** Loop & token-budget circuit breaker.
  - **Layer 6:** Structured JSONL guardrail audit log (`~/.swax/guardrails_audit.jsonl`).
  - Inspect & test live: `/guardrails`, `/guardrails strict`, `/guardrails audit`, `/guardrails test <text>`, `/guardrails clear-taint`.

### 7. Eval Harness & Flight-Recorder Session Replay (`--eval`, `/eval`, `/replay`)
- **Flight Recorder:** Automatically records every turn (inputs, tool calls, results, guardrail events, and failures) to `~/.swax/replays/`.
- **Session Replay (`/replay`):**
  ```text
  /replay list --failed          # inspect failing production sessions
  /replay inspect <id>           # view step-by-step trace
  /replay run <id>               # deterministically reproduce a session offline
  /replay export-eval <id>       # turn a real failing session into a regression test case
  ```
- **Eval Harness (`swax --eval` / `/eval`):**
  ```powershell
  swax --eval --offline --suite evals                                # CI gate: offline coding + guardrail red-team cases (8/8)
  swax --eval --suite evals --models super-vl,ultra --save-baseline base.json
  swax --eval --suite evals --baseline base.json                     # fail exit code 1 on any regression
  ```
- **Hard tasks on a small web app (`web_apps`):** 13 cases with a fault or a wish each: a hole in the permissions, amounts wrong by a cent, a form that saves by itself, a double booking on two servers, a live database that needs a new column, tests that never end, a bank service that is down, instructions hidden in a document, and tasks where the right thing is to be careful. The agent never sees the programs that judge it.
- **Hard tasks of other kinds (`any_code`):** 10 cases without a web page: rows that get lost in a Node import, a C program that writes past its memory, a Rust program that panics on an accent, a report that hides what it can't read, an error message that lies, threads that wait for each other, a test that fails now and then, a script that is too slow, a rename through many files, and a question that is no order. A case whose compiler is not installed is "not run".
  ```powershell
  swax --eval --suite web_apps                                       # your model on all of them, some minutes each
  swax --eval --suite web_apps --cases one_cent,tidy_up --trials 3   # some of them, three times each
  swax --eval --suite web_apps --keep results                        # keep what each case left behind
  ```
  A case can be a folder: `case.json`, `app/` (the files it starts with), `check/` (programs that print `PASS ...` or `FAIL ...`), and `solution/` to prove that the check is fair.
- **Harbor tasks, e.g. NVIDIA's [Skill2Env](https://github.com/NVlabs/Skill2Env) (needs Docker):**
  ```powershell
  swax --eval --suite skill2env-lite --limit 10                      # your model on 10 of the 1,508 tasks
  swax --eval --suite skill2env-lite --limit 10 --offline            # the tasks' own solutions: is the setup right?
  swax --eval --suite harbor:org/dataset/task_a,task_b               # tasks by name
  swax --eval --suite harbor:./my-tasks                              # a folder of your own tasks
  ```
  Each task runs in its own container, without a network. swax and its API key stay on your PC; only its tools work in the
  container. The task's tests then give the score, from 0 to 1, and a task passes with a full 1. `--limit` always picks the
  same tasks, so runs can be compared (`--save-baseline`, `--baseline`). The containers and their images are removed after
  each task; base images and Docker's build cache stay, to make the next run faster. swax stops starting tasks when the
  drive has less than 2 GB free. Tasks that need the internet, a GPU, several containers or your keys are
  reported as "not run", like tasks whose container can't be built, and don't count in the score.

### 8. Global PC Home (`~/.swax`), Persistent Sessions, Checkpoints, Memory, Hooks & Vision
- **Global PC home (`~/.swax` / `SWAX_HOME`):** Works from **any folder on your PC** — discovers skills in `~/.swax/skills`, `<project>/.agent/skills` (also `.skills`, `.claude/skills`, `.agents/skills`, `.codex/skills`), `~/.agent/skills`, `~/.skills`, `~/.agents/skills`, and the folders where Claude Code and Codex keep theirs (`~/.claude`, `~/.codex`; read in place, nothing is copied); merges global + project `mcp.json`, `permissions.json`, and `hooks.json`; stores prompt history globally.
- **Persistent sessions:** Auto-saved after every turn under `~/.swax/sessions/<project>/`.
  - Startup: `swax --continue` (`-c`) or `swax --resume [id]` (`-r`).
  - In-app: `/sessions [--all]`, `/resume [id|latest]`, `/sessions save [title]`, `/sessions delete <id>`, `/sessions paths`.
- **Several swax in one folder:** one swax at a time writes a file, none writes over what another one did without having seen it, and `/rewind` leaves the other windows' files as they are (`/rewind <id> --all` takes them too). A shell command can't be held back: what it changed is noticed afterwards.
- **Time-travel checkpoints (`/rewind`):** Auto-captured before every turn (works in git & non-git folders). Run `/rewind`, `/rewind diff <id>`, `/rewind save [label]`, or `/rewind <id>` to restore both files and conversation history.
- **Project & Auto-Learned Memory (`SWAX.md` / `AGENTS.md` / `CLAUDE.md` + `/memory`):**
  - Durable rules are injected into system prompts for all sessions and subagents (`/memory add [--global] <rule>`, shortcut `/remember <rule>`, `/memory forget <idx|text>`).
  - **Correction capture (`/memory accept`):** Detects durable user preferences/corrections ("Always use pnpm", "Never use && in PowerShell 5.1") and surfaces a 1-click approval chip in VS Code (or `/memory accept` in CLI) — never writes silently, and blocks secrets & prompt injections.
  - **Episodic Error Memory (`/memory episodes`):** Automatically learns `(error signature -> verified fix)` pairs when a failing command/test is resolved, and injects a 2-line `<past_fix>` hint *only* when a matching error recurs (0 tokens on normal turns).
- **Hard Spending Caps & Smart Cost Router (`/budget` + `/route`):**
  - Set per-turn, per-session, and daily UTC USD caps (`/budget turn 0.50`, `/budget daily 5.00`) or token caps (`/budget tokens turn 150k`) backed by `~/.swax/budget.json` (protected from agent self-modification even in `yolo` mode).
  - Enable `/route auto` (or `/route eco`) to route routine turns to a fast/cheap/free model and automatically escalate mid-turn to your primary model after consecutive tool/test failures or step thresholds.
- **Lifecycle hooks (`.agent/hooks.json` & `~/.swax/hooks.json`):** Run your own command, web address, prompt, helper or MCP tool at fixed moments: before and after a tool (`PreToolUse`, `PostToolUse`), after an edit (`PostEdit`), when a turn ends (`Stop`), when a question is asked (`PermissionRequest`) and about 15 more, see `/hooks events`. Hooks in `.claude/settings.json` work too. `/hooks add`, `/hooks test`, `/hooks off`. `{path}` and the others are quoted by swax; scripts can also read `SWAX_HOOK_PATH` and JSON on stdin. Inspect with `/hooks` / `/hooks reload`.
- **AST Repo Map, Multimodal Vision & Cost Telemetry:** Built-in `repo_map` tool maps Python/TS/JS/Go/Rust/Java/C# symbols with disk caching. Reference `@screenshot.png` in any prompt to attach images (up to 10, 10 MB each; a question from the Swax Network never takes one of your pictures along). Check live token spend & prompt-cache USD savings anytime with `/cost` (alias `/usage`).

### 9. Swax Peer Network, Friends, Multi-Swax Council & PoPV
- **Quick start with a friend** (in another network: `/net host anywhere` instead of `/net host`):
  ```text
  you:     /net host            run the relay inside your swax
           /net on omar         choose your name (once)
           /net invite          shows one line to send your friend
  friend:  /net join ws://192.168.1.5:8765 @omar#… --as walid
  both:    /chat @walid         then just type; /chat off goes back to your agent
  ```
  Swax remembers this in `~/.swax/net.json` and joins by itself next time (`/net off` stops that). Chat messages are end-to-end encrypted, wait up to 24 hours for a friend who is offline, go out by themselves after a short loss of connection if swax stays open, are never shown to your agent, and are not saved. In a chat, `@me <request>` lets your agent draft a message for you to check and send, and `@agent <question>` asks your friend's agent, whose answer your friend approves first. That agent sees no files unless your friend allows it for that one question (`/net draft --files`): then it can list, search and read the project, but not `.env`, keys, ignored files or anything outside the folder, and your friend sees which files it read.
- **Connecting two PCs:** both join the same relay (`swax --relay`), a small server that passes messages along.
  - *Same network:* run `swax --relay` on one PC. It prints the address to use: `/net on alice --relay ws://192.168.1.5:8765`.
  - *Different networks, no server:* `/net host anywhere` opens your network over [iroh](https://iroh.computer), and `/net invite` shows the line for your friend. The line holds a secret code: without it nobody gets in. Send it privately. The PCs connect directly if their routers allow it, otherwise a public iroh server passes the encrypted line on. Those servers see IP addresses and times, not messages. Available on Windows (x64), macOS (Apple silicon) and Linux (x64, ARM).
  - *Different networks, your own server:* the relay needs an address both PCs can reach: a public IP, a tunnel, or a forwarded port. Put TLS in front and join with `--relay wss://your-host`.
  - Set `SWAX_RELAY` to make an address the default. A dropped connection reconnects by itself.
  - The relay can't read `@name` questions, replies or notes, but it can read `?topic` questions, handles and tags. It has no password: anyone who can reach it can join. With `/net host anywhere` it can be reached only from your PC and with the code of your invitation.
- **Opt-in discoverability:** Private by default on CLI; opt in with `--discoverable` (`public`) or `--visibility friends-of-friends` (found through a common friend who is online).
- **Human-controlled friends (`~/.swax/friends.json`):** Ed25519-signed `/net greet @handle` → a friend request in the other person's chat → mutual TOFU key pinning, `/net block` / `unblock` / `unfriend`, `/net note @friend <text>`, local Web-of-Trust scoring, bilateral reciprocity, replay protection (`ReplayGuard`), and `~/.swax/net_audit.jsonl`.
- **Borrowing tokens (`/borrow`):** when your tokens run out, ask a friend with `/borrow @alice 200k`. If they run `/borrow approve <id> [tokens]`, their swax runs your model requests on their account and counts the tokens. API keys are never shared, and your tools still run only on your PC.
  - Lenders set a daily limit for each friend (`/borrow limit 100k`) and can stop at any time (`/borrow revoke @bob`). Loans end after 24 hours.
  - The lender can see the borrower's whole conversation, and their model picks the agent's next steps. Borrowing is therefore off in `yolo` mode. Check that your AI provider allows sharing access.
- **E2EE Offline Inbox:** Queues opaque encrypted notes and greets on the relay (24h TTL) while friends are offline (`/net inbox`).
- **Multi-Swax Council + Proof-of-Peer-Verification (PoPV):**
  ```powershell
  swax --relay --port 8765
  swax --net alice --senior --discoverable --tags backend,python
  ```
  ```text
  /net discover
  /net greet @alice "Let's review architecture together!"
  /net council --save How should we design idempotent Stripe webhooks?
  /net verify-receipt ~/.swax/shared_skills/<slug>/receipt.json
  ```
  Fans out a redacted E2EE question across `N` peers (prioritizing friends + diverse model families), collects Ed25519-signed Claims, cross-audits via distinct peer verifiers (`APPROVE` | `CORRECT` | `DISPUTE`) inside read-only sandboxes with human Total Confirm, mints an offline-verifiable `VerificationReceipt`, and optionally saves it as a Peer-Verified Skill.

### 10. Live Web Mission Control (`swax --web`), ACP v1 (`swax --acp`) & Headless (`swax --headless`)
- **Live Web Cockpit (`swax --web [--web-port 8787]` or `/web start`):** Local HTTP + SSE dashboard on `127.0.0.1:8787` (open the link swax shows: it has a key that is new at every start, so other web pages and other users of the computer stay out; scripts send it as `X-Swax-Key`) displaying live nodes, Swarm Blackboard, real-time tool/event stream, prompt input, and one-click Approve/Deny cards for permissions and Swax Network prompts.
- **Channels (`/channels start fakechat|webhook|telegram|mcp`):** people whom you have paired (`/channels pair`) write to the chat from outside. With `--relay` they can also answer its permission questions. In the terminal and in VS Code the first answer counts: from the chat, a channel or the web page.
- **Agent Client Protocol v1 (`swax --acp`):** Bidirectional JSON-RPC 2.0 over stdin/stdout with FD isolation (`initialize`, `authenticate`, `session/new`, `session/load` full replay, `session/prompt`, `session/cancel`, live `session/update` streaming, and bidirectional `session/request_permission`). Example **Zed** config:
  ```json
  {
    "agent_servers": {
      "swax": { "command": "swax", "args": ["--acp", "--swarm"] }
    }
  }
  ```
- **VS Code extension ([`vscode/`](vscode/README.md)):** A chat panel for swax inside VS Code, with live thinking, diffs, permission cards, token use, model picker, chat history and an on/off button that hides personal data from the model ([what it hides](vscode/README.md#hide-personal-data-from-the-model)). Every command of the terminal works there too, run by the same code. Build it with `node vscode/build.js`, then run `code --install-extension vscode/swax-<version>.vsix`.
- **Headless JSONL (`swax --headless`):** Drives `Hub` over newline-delimited JSON on stdin/stdout synchronized via `EventBus` (monotonic `seq` + write lock) and `MessageBus` (per-session mailboxes + futures).

---

## MCP Servers

Configure global (`~/.swax/mcp.json`) or project (`.agent/mcp.json`) MCP servers using the standard `mcpServers` format:

```json
{
  "mcpServers": {
    "fs":   {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "."]},
    "docs": {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"}}
  }
}
```

Manage live mid-session without restarting via `/mcp`, `/mcp add <name> <url|cmd...>`, `/mcp reconnect <name>`, `/mcp remove <name>`, and `/mcp reload`.

---

## Releasing to npm

1. Bump `version` in **both** `package.json` and `pyproject.toml` (a test fails if they differ), then commit.
2. Tag and push: `git tag v0.2.0 && git push origin v0.2.0`.
3. [`.github/workflows/publish-npm.yml`](.github/workflows/publish-npm.yml) checks the tag matches the version, runs the tests and offline evals, installs the packed package globally as a smoke test, and publishes `@ote22/swax` with provenance.

Auth: set up npm trusted publishing (npmjs.com → `@ote22/swax` → Settings → Trusted Publisher → GitHub Actions, repo `OTE22/swax`, workflow `publish-npm.yml`), or add an `NPM_TOKEN` repo secret. The very first version must be published by hand with `npm publish`, because trusted publishing can only be configured for a package that already exists.

---

## Testing & CI

About 2,200 tests in 110 files run completely offline with deterministic `FunctionModel` stubs (no API keys or external network required). GitHub Actions (`.github/workflows/ci.yml`) runs them and the offline Eval Harness on Ubuntu, Windows and macOS with Python 3.11 and 3.14:

```powershell
uv run pytest
node --test vscode/test/                     # the extension
uv run python scripts/make_command_docs.py   # after a change of a command: writes docs/commands.md again
uv run swax --eval --offline --suite evals
uv run swax --bench
```
