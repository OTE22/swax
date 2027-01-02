# Development

[← All guides](README.md)

- [Get the code running](#get-the-code-running)
- [Tests](#tests)
- [Where is what](#where-is-what)
- [Why it is fast](#why-it-is-fast)
- [Release](#release)
- [The pictures in these guides](#the-pictures-in-these-guides)

## Get the code running

```bash
git clone https://github.com/OTE22/swax.git && cd swax
uv sync
uv run python main.py                        # swax from this folder
uv tool install --editable .                 # or: `swax` everywhere uses this folder
```

The extension needs no build tools:

```bash
cd vscode
node build.js                                # makes swax-<version>.vsix
```

## Tests

```bash
uv run pytest                                # more than 5,200 tests in 155 files
node --test vscode/test/                     # the extension
uv run swax --eval --offline --suite evals   # the basic cases and the attacks on the guardrails
uv run python scripts/make_command_docs.py   # after a change of a command: writes docs/commands.md again
uv run swax --bench                          # how fast it is on this computer
```

The tests need no key and no network: pretend models play the answers. [GitHub](../.github/workflows/ci.yml) runs them and the offline evals on Linux, Windows and macOS, with Python 3.11 and 3.14.

Found a bug? Write a test that fails because of it, then repair it.

## Where is what

```mermaid
flowchart TB
    T["Terminal<br>cli/app.py, gui.py"] --> H
    V["VS Code extension<br>vscode/"] -->|cli/acp.py| H
    W["Web page, scripts<br>cli/web.py, headless.py"] --> H
    H["Hub: chats and helpers<br>hub.py, bus.py"] --> A["One agent<br>harness.py"]
    A --> C["What the model sees<br>context/"]
    A --> TO["What it can do<br>tools/"]
    A --> S["What it may do<br>security/"]
    A --> M["Models<br>providers.py"]
```

<details>
<summary><b>Every file, one by one</b></summary>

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
tests/                         Offline tests: more than 5,200 in 155 files
vscode/                        The VS Code extension and its own tests
docs/                          The guides. commands.md is written by scripts/make_command_docs.py
```

</details>

## Why it is fast

- **Nothing is looked up before it is needed.** Docker and the other sandbox programs are searched for only at the first command.
- **Lists are kept between starts.** The skills and the map of the code (`~/.swax/cache/`) are read again only for files that changed.
- **Fast search.** `grep` uses ripgrep (`rg`) if you have it, and otherwise its own search.
- **Reading at the same time.** Up to 6 reading tools run side by side. Tools that change something wait for each other, so `/steer` can always step in cleanly.
- **Answers as they come,** in the terminal and over ACP, and connections to the provider stay open between turns.
- **A smaller model for small work,** if you set [`FAST_MODEL`](models.md#settings-with-environment-variables).

`swax --bench`, or `/bench`, measures it on your computer.

## Release

1. Raise `version` in **both** `package.json` and `pyproject.toml` (a test fails if they differ), and in `uv.lock`. Commit.
2. `git tag v0.3.5 && git push origin v0.3.5`, with your version.
3. [publish-npm.yml](../.github/workflows/publish-npm.yml) checks that tag and version fit, runs the tests and the offline evals, installs the package once to try it, and publishes `@ote22/swax` with provenance.

**Signing in to npm:** set up trusted publishing (npmjs.com → `@ote22/swax` → Settings → Trusted Publisher → GitHub Actions, repository `OTE22/swax`, workflow `publish-npm.yml`), or add an `NPM_TOKEN` secret to the repository. The very first version of a package must be published by hand with `npm publish`.

The extension has its own version, in `vscode/package.json`.

## The pictures in these guides

They show the real swax in a small demo project with invented people. Edits, commands and test results are real. The answers of the model were written beforehand, so that the pictures can be made again and cost nothing. The pictures of the walk-through come from an earlier version, with a real model.
