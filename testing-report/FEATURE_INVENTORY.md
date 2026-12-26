# Features

| Feature | Where | Tested in this campaign |
|---|---|---|
| Chat in the terminal, one shot, pipes, JSON | `swarm/cli` | yes |
| Chat in VS Code, permission cards, changes, history | `vscode` | main parts |
| Files, search, shell, tests, Git | `swarm/tools` | yes |
| Web search and pages, HTTP | `swarm/tools/web_tools.py` | unit tests only |
| Computer control | `swarm/tools/computer*.py` | unit tests only |
| MCP servers | `swarm/tools/mcp_client.py` | yes, with a small local server |
| Skills, memory files, todo list | `swarm/context` | partly |
| Context view, trimming, summary | `swarm/context` | yes |
| Permissions, guardrails, sandbox, folder trust | `swarm/security` | yes, on Windows |
| Data masking | `swarm/security/masking.py` | yes |
| Documents: Word, Excel, PowerPoint, PDF, databases | `swarm/context/documents.py` | yes |
| Helpers, swarm, board, work trees | `swarm/hub.py` | partly |
| Network with friends, borrowing | `swarm/net` | host, join, invite; the rest unit tests only |
| Search by meaning, Voice | `swarm/meaning`, `swarm/voice` | no |
| Checkpoints, sessions, replay | `swarm/checkpoints.py`, `sessions.py` | yes |
