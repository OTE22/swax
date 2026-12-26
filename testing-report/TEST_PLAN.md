# Plan

| Layer | How | Script |
|---|---|---|
| Unit and integration | pytest, four parts at once; `node --test` | `uv run pytest`, `cd vscode && node --test` |
| Commands | the installed program in a real console | `pty_cli.py`, `pty_expect.py`, `pty_trust.py` |
| Whole session | real console, real model, judged by the files | `workflow.py` |
| Providers | their real servers | `providers.py`, `real_openrouter.py`, `real_parallel.py` |
| Bad servers | a server that breaks every rule | `chaos.py` |
| Damaged files, killed process | | `recovery.py` |
| Security | harmless attacks in throwaway folders | `hostile_repo.py`, `permission_attacks.py` |
| Load | many agents in one process | `stress.py` |

A test passes only when it was run and what it asks for was seen. What could not be run is BLOCKED or NOT TESTED, never PASS.
