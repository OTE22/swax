# Architecture

swax is one Python program with several faces. All of them use the same engine, so a fix in the engine reaches all of them.

```
swax (swarm/cli/app.py)      terminal ─┐
swax -p (oneshot.py)         one shot ─┤
swax --headless              JSON lines┤→ Hub (hub.py) → Harness (harness.py) → Pydantic AI agent → provider
VS Code extension (vscode/)  → swax --acp (cli/acp.py) ─┘        │
/web (browser)                         ┘                        ├ ContextEngineering (context/): prompt, trimming, summary
                                                                ├ Toolbox (tools/): files, shell, search, web, computer, MCP servers
                                                                ├ PermissionPolicy, Guardrails, Sandbox, trust, masking (security/)
                                                                └ PatientModel (resilience.py): waiting, another free model
```

| Part | Size (lines) | Notes |
|---|---|---|
| `swarm/cli` | 11,900 | terminal, one shot, ACP server for editors |
| `swarm/tools` | 7,900 | files, shell, search, MCP client, computer control |
| `swarm/net` | 4,800 | network between friends |
| `swarm/security` | about 4,100 | permissions, guardrails, sandbox, masking, folder trust |
| `vscode` | 3,600 | plain JavaScript, no build step for the code |

**Order of the checks for one tool call:** deny rules, plan mode, always-ask rules, session policy, full access, dangerous command, secret file, outside the folder, allow rules, default of the mode.

**Where settings come from:** `~/.swax` always counts. A project's own `.agent/*.json`, `.env` addresses and programs count only after the user's yes (`swarm/security/trust.py`, new in this campaign). Keys are in the key store of the system, never in a file.

**Duplicated logic found:** none in the engine. The terminal and VS Code draw the same events in two places (`cli/runner.py` and `cli/acp.py`), so every new kind of event needs both.
