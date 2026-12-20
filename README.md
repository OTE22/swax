# SWARM-OF-AGENT (`swax`)

A production-grade coding agent in the terminal built on [Pydantic AI](https://ai.pydantic.dev) — featuring **parallel git-worktree swarms**, **ephemeral subagents**, **multi-backend execution sandboxing** (gVisor, microVM, Docker, Bubblewrap, Seatbelt, Win32 Job), **4-mode tool permissions**, **resilient MCP**, **Agent Client Protocol (ACP v1)**, a **Live Web Mission Control Cockpit**, **time-travel checkpoints**, **project memory & lifecycle hooks**, and an **E2EE Proof-of-Peer-Verification (PoPV) developer network**.

```powershell
swax                                                    # interactive CLI (default model super-vl)
swax -p "explain this repo"                             # one-shot mode (like `claude -p`): prints ONLY the final answer
git diff | swax -p "review this diff for bugs"          # pipe stdin directly into `swax -p` (add `--json` for JSON output)
swax ultra                                              # nemotron-3-ultra
swax --swarm                                            # coordinator mode: parallel fan-out, worktrees & merge
swax --web                                              # launch Live Web Mission Control at http://127.0.0.1:8787
swax --continue                                         # (-c) resume latest saved session for this folder
swax --resume <id>                                      # (-r) resume a specific saved session from ~/.swax/sessions/
swax --sandbox gvisor                                   # auto | gvisor | microvm | docker | bubblewrap | seatbelt | os | workspace | off
swax --permissions auto-edit                            # default | auto-edit | plan | yolo (or --yolo)
swax --guardrails strict                                # 6-layer AI guardrails: relaxed | standard | strict | off
swax --eval --offline --suite evals                     # run Eval Harness regressions + guardrail red-team CI gate
swax --acp                                              # Agent Client Protocol (v1) JSON-RPC 2.0 server (Zed, IDEs)
swax --headless                                         # JSON lines on stdin/stdout for scripts & orchestrators
swax --relay --port 8765                                # run a Swax Network Relay server
swax --net alice --senior --discoverable --tags python  # join the Swax Peer Network on startup
uv run pytest                                           # run full offline test suite (134 tests, zero LLM calls)
```

---

## Global Installation (Any CLI, Any OS)

Install `swax` globally so it works from **any folder on your PC** (just like `claude`):

**Option 1 — `npm` (Node.js ≥ 18):**
```powershell
npm install -g github:OTE22/swax
```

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

Create a `.env` file with your provider key (default OpenRouter/Nemotron uses `API_KEY=<your key>`):

| Model spec | Provider | Required env var |
|---|---|---|
| `super-vl`, `ultra`, `nvidia/...` | OpenRouter | `API_KEY` or `OPENROUTER_API_KEY` |
| `openai:<model>` | OpenAI | `OPENAI_API_KEY` (`OPENAI_BASE_URL` optional) |
| `ollama:<model>` | Local Ollama | `OLLAMA_BASE_URL` (default `http://localhost:11434`) |
| `compat:<model>` | OpenAI-compatible | `BASE_URL` and `API_KEY` |
| `anthropic:<model>`, `groq:<model>`, ... | Any Pydantic AI provider | Provider key + `uv add "pydantic-ai-slim[<provider>]"` |
| `test`, `test:<answer>` | Offline fake model | None |

*(Optional: set `SWAX_SUBAGENT_MODEL=<spec>` to use a faster/cheaper model for ephemeral subagents.)*

---

## Repository Layout

```text
main.py                        Entry point
swarm/
  hub.py                       Multi-session asyncio Hub, parallel `run_swarm`, git worktree diff/merge
  bus.py                       EventBus (events out) and MessageBus (commands in)
  harness.py                   Model + Toolbox + ContextEngineering + HookManager + Vision wired together
  workspace.py                 Per-session root folder, scratch dir, sandbox, foreground/background procs
  paths.py                     Global system-PC home (~/.swax, ~/.agent, ~/.skills) usable from any folder
  sessions.py                  Persistent cross-folder sessions (~/.swax/sessions/) with ModelMessage + Todo replay
  checkpoints.py               Time-travel filesystem + history snapshots (~/.swax/checkpoints/) & /rewind
  hooks.py                     Lifecycle hooks engine (.agent/hooks.json & ~/.swax/hooks.json)
  providers.py                 Model spec resolver ("ultra", "openai:...", "ollama:...", "test")
  context/
    engineering.py             ContextEngineering: cache-stable prompt, <live_context>, offload, trim, summary, steering
    memory.py                  Auto-loads SWAX.md / AGENTS.md / CLAUDE.md + durable ~/.swax/memory/ rules
    vision.py                  Multimodal @image.png attachment loader (BinaryContent)
    scratch.py                 Universal tool output capping + scratchpad offload + plan.md
    todos.py                   Session TodoList (write_todos)
    skills.py                  Project (.agent/skills, .skills) + global (~/.swax/skills, ~/.agent/skills, ~/.skills) discovery
  tools/
    toolbox.py                 23 built-in local tools + dynamic MCPManager registry
    local.py                   Shell (bash/powershell/background + Win32 Job kill), safe file ops, env_check
    git_http.py                git_status, git_diff, git_log, http_request
    search.py                  grep, glob
    repo_map.py                Incremental AST/symbol repo map (Python, TS/JS, Go, Rust, Java, C#)
    mcp_client.py              Resilient MCPManager (fault isolation, timeouts, reconnect, live add/remove/reload)
    subagent.py                Ephemeral `task(description, mode="explore"|"verify")` subagents (MAX_TURNS=12)
    agents.py                  Coordinator tools (swarm_run, merge_agent, spawn_agent, message_agent, wait_for_agents) + send_message
    swarm_board.py             Shared thread-safe Swarm Blackboard & atomic task queue
  security/
    sandbox.py                 gVisor, microVM (Kata/Firecracker/Lima/Multipass/WSL2), Docker, Bubblewrap, Seatbelt, Win32 Job
    permissions.py             4-mode permission engine (default, auto-edit, plan, yolo), dangerous-cmd & secret checks
  net/
    identity.py                Ed25519 signing, X25519+ChaCha20Poly1305 E2EE, secret redaction, shared skills
    social.py                  Friends store (TOFU key pinning, blocking), ReplayGuard, AuditLog, reciprocity, Web-of-Trust & PoPV crypto
    ws.py                      Stdlib-only asyncio RFC 6455 WebSocket client/server (ws:// and wss://)
    relay.py                   swax --relay: visibility rules, greet/verify routing, rate limiting, E2EE offline inbox
    node.py                    SwaxNode: 3-Gate Total Confirm, read-only consultant/verifier sandboxes, Multi-Swax Council & PoPV
  cli/
    app.py                     Interactive CLI loop, flags, and all /commands
    runner.py                  Terminal Hub client: auto-save sessions, checkpoints, web cockpit, event rendering
    gui.py                     Rich terminal cockpit, live tool cards, node topology, HUD pills, prompt_toolkit input
    popup.py                   Native desktop popups (tkinter) for permissions, friend requests & Total Confirm
    web.py                     swax --web: Live Web Mission Control Cockpit (HTTP + SSE)
    acp.py                     swax --acp: Agent Client Protocol v1 JSON-RPC 2.0 server
    headless.py                swax --headless: JSONL automation API
tests/                         13 offline test suites (124 tests)
```

---

## Core Features & Commands

### 1. Live Steering (While the Agent Works)
| Command | Behavior |
|---|---|
| `/steer <msg>` | Skips queued unexecuted tools and redirects the agent immediately |
| `/btw <msg>` | Injects extra context at the next step without skipping current tools |
| `/followup <msg>` | Queues a follow-up prompt to run automatically when the turn finishes |
| `/pending` | Shows queued steer, btw, and follow-up messages |
| `/stop` / `Ctrl+C` | Stops the active turn, subagent, and foreground shell cleanly |

### 2. Ephemeral Subagents (`task` & `/subagent`)
- **Automatic delegation:** The lead LLM automatically delegates multi-file searches (`mode="explore"`, strictly read-only) or noisy test suites (`mode="verify"`, adds sandboxed shell) to a throwaway subagent (`MAX_TURNS=12`, wall-clock timeout, report cap, inherited sandbox & permissions, cancellation propagation) — aided by automatic `<live_context>` nudges at ≥ 45% context usage or ≥ 3 consecutive read/search steps.
- **Manual usage:**
  ```text
  /subagent where is authentication handled?
  /subagent --verify run pytest tests/test_auth.py and report failures
  /subagent --keep --model ollama:qwen3:8b map the API routes
  ```

### 3. Parallel Swarm, Git Worktrees, Safe Merge & Shared Blackboard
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
- **Guided `/autopilot`:**
  ```text
  /autopilot --worktree --verify-peers Build rate-limited /v2/upload endpoint with full tests
  ```

### 4. Execution Sandboxing & 4-Mode Permissions
- **Sandbox backends (`--sandbox` / `/sandbox`):**
  Probes **workspace-local binaries** (`<root>/.agent/bin`, `<root>/bin`, `<root>/tools`, `<root>`), `~/.swax/bin`, and system `PATH`:
  - `auto` (default): `gvisor` → `microvm` (Kata / `SWAX_MICROVM_CMD`) → `docker` → OS native (`seatbelt` on macOS, `bubblewrap` → `firejail` → `unshare` on Linux, `win-job` on Windows) → `workspace`.
  - Explicit modes: `gvisor`, `microvm` (Kata, Lima, Multipass, Firecracker, Cloud Hypervisor, WSL2), `docker`, `bubblewrap` (`bwrap`), `seatbelt` (`sandbox-exec`), `os`, `workspace`, `off`.
  - Scrubs secret env vars (`API_KEY`, `SECRET`, `TOKEN`, `PASSWORD`, `PRIVATE_KEY`, etc.) and blocks network by default (`/sandbox net on|off`, `/sandbox image <name>`).
- **Permissions (`--permissions` / `/permissions`):**
  - `default`: auto-allows safe reads; prompts before edits, shell, HTTP, MCP, or sensitive/outside-workspace paths.
  - `auto-edit`: auto-allows workspace file edits; still prompts for shell, deletes, and dangerous commands.
  - `plan`: strict read-only analysis mode.
  - `yolo`: auto-allows everything except explicit `deny` rules.
  - Persistent rules merge global `~/.swax/permissions.json` + project `.agent/permissions.json` (`/perm allow bash:pytest*`, `/perm deny bash:rm*`).

### 5. Global PC Home (`~/.swax`), Persistent Sessions, Checkpoints, Memory, Hooks & Vision
- **Global PC home (`~/.swax` / `SWAX_HOME`):** Works from **any folder on your PC** — discovers skills in `<project>/.agent/skills`, `<project>/.skills`, `~/.swax/skills`, `~/.agent/skills`, `~/.skills`, and `~/.agents/skills`; merges global + project `mcp.json`, `permissions.json`, and `hooks.json`; stores prompt history globally.
- **Persistent sessions:** Auto-saved after every turn under `~/.swax/sessions/<project>/`.
  - Startup: `swax --continue` (`-c`) or `swax --resume [id]` (`-r`).
  - In-app: `/sessions [--all]`, `/resume [id|latest]`, `/sessions save [title]`, `/sessions delete <id>`, `/sessions paths`.
- **Time-travel checkpoints (`/rewind`):** Auto-captured before every turn (works in git & non-git folders). Run `/rewind`, `/rewind diff <id>`, `/rewind save [label]`, or `/rewind <id>` to restore both files and conversation history.
- **Project memory (`SWAX.md` / `AGENTS.md` / `CLAUDE.md` + `/remember`):** Automatically injected into system prompts for all sessions and subagents. Use `/remember [--global] <rule>` and `/memory [list | forget <idx|text> | path]`.
- **Lifecycle hooks (`.agent/hooks.json` & `~/.swax/hooks.json`):** Run custom commands on `PreToolUse` (with `block_on_fail: true`), `PostToolUse`, `PostEdit`, `OnTurnDone`, `OnSwarmDone`, `OnPoPVVerified`. Inspect with `/hooks` / `/hooks reload`.
- **AST Repo Map & Multimodal Vision:** Built-in `repo_map` tool maps Python/TS/JS/Go/Rust/Java/C# symbols with incremental mtime caching. Reference `@screenshot.png` in any prompt to attach images (`BinaryContent`) to Vision-Language models.

### 6. Swax Peer Network, Friends, Multi-Swax Council & PoPV
- **Opt-in discoverability:** Private by default on CLI; opt in with `--discoverable` (`public`) or `--visibility friends-of-friends`.
- **Human-controlled friends (`~/.swax/friends.json`):** Ed25519-signed `/net greet @handle` → desktop Friend Request popup → mutual TOFU key pinning, `/net block`, local Web-of-Trust scoring, bilateral reciprocity, replay protection (`ReplayGuard`), and `~/.swax/net_audit.jsonl`.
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

### 7. Live Web Mission Control (`swax --web`), ACP v1 (`swax --acp`) & Headless (`swax --headless`)
- **Live Web Cockpit (`swax --web [--web-port 8787]` or `/web start`):** Local HTTP + SSE dashboard (`http://127.0.0.1:8787`) displaying live nodes, Swarm Blackboard, real-time tool/event stream, prompt input, and one-click Approve/Deny cards for permissions and Swax Network prompts.
- **Agent Client Protocol v1 (`swax --acp`):** Bidirectional JSON-RPC 2.0 over stdin/stdout with FD isolation (`initialize`, `authenticate`, `session/new`, `session/load` full replay, `session/prompt`, `session/cancel`, `session/update`, and bidirectional `session/request_permission`). Example **Zed** config:
  ```json
  {
    "agent_servers": {
      "swax": { "command": "swax", "args": ["--acp", "--swarm"] }
    }
  }
  ```
- **Headless JSONL (`swax --headless`):** Drives `Hub` over newline-delimited JSON on stdin/stdout (`prompt`, `steer`, `btw`, `followup`, `stop`, `spawn`, `subagent`, `swarm_run`, `merge_agent`, `board_*`, `session_*`, `sandbox_*`, `perm_*`, `mcp_*`, `net_*`, `shutdown`).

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

## Testing

All 124 tests run offline with deterministic `FunctionModel` stubs (no API keys or external network required):

```powershell
uv run pytest
```
