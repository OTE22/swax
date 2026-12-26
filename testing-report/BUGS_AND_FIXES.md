# Bugs found and fixed

23 found, 23 fixed. Every fix except M-002's wording has an automatic test.

| ID | Priority | What | Fix |
|---|---|---|---|
| B-001 | P3 | `swax --version` showed the version of the day it was installed | reads the version of its own folder |
| B-002 | P3 | An unknown provider was reported as a missing key | says which providers there are |
| B-003 | P2 | `slow command &#124; swax -p` dropped the text without a word | waits, reads everything, or says that nothing came |
| B-004 | P1 | Models that cost $0.04 to $0.10 for every request were listed as free | the price for a request counts, and the price beats the name |
| B-005 | P2 | `--json` named the model that was asked, not the one that answered | `model` answered, `model_asked` was asked |
| B-006 | P0 | A project's own hooks, MCP servers, rules, `.env` and programs were used without a question | `swarm/security/trust.py` |
| B-007 | P0 | A `git.exe` in the project ran instead of Git | `swarm/__init__.py` |
| B-008 | P1 | An allow rule also allowed whatever was chained behind it | `swarm/security/commands.py` |
| B-009 | P1 | Several secret files were read without a question | same |
| B-010 | P2 | Many destructive commands were not recognised | same |
| B-011 | P1 | Deny rules could be walked around | same |
| B-012 | P1 | A search showed the contents of secret files | `swarm/tools/search.py` |
| B-013 | P2 | A server that says "try in a second" for ever got over 70 requests | waits longer each time; 24 requests, then it ends |
| B-014 | P1 | Keys could appear in error messages | `resilience.without_keys` |
| B-015 | P2 | An answer cut at the length limit was shown as complete | said in the terminal, in `-p` and in VS Code, with Continue |
| B-016 | P3 | A very long name after `/model` froze the terminal for over a minute | long texts are not compared or completed |
| B-017 | P3 | `/provider usage` showed nothing; `/help x` and `/diff --x` ignored what they did not know | they say it |
| B-018 | P2 | A reopened chat showed a stopped answer as if it were complete | marked |
| B-019 | P1 | An installation from the folder kept old packages: saved keys could not be read, and Anthropic, Google, Groq and Mistral did not work. Nothing said why | swax names what is missing, `--update` repairs it. This computer is repaired |
| B-020 | P3 | OpenCode said "no model" when the key was wrong | shows the real reason |
| B-021 | P2 | One damaged `mcp.json` stopped swax completely | left out, and the file is named |
| M-001 | P1 | A hidden name appeared as `[[name-...]]` with some free models | empty pieces no longer end a text |
| M-002 | P2 | A greeting made the agent explore the whole project | a rule in the prompt, tried with a real model |

Found afterwards by CI on Linux and macOS (not in the ledger):

| | | Problem | Now |
|---|---|---|---|
| B-022 | P1 | macOS: a deny rule on `.env` was walked around with `.ENV` | capitals never matter in deny and ask rules |
| B-023 | P3 | Linux, macOS: paths written the Windows way did not ask first; `file:///` addresses did not on Windows either | they ask |
| B-024 | P2 | Linux: a hidden sideways scroll bar stopped scrolling in a window | bars without a size are left out |
| B-025 | P4 | `/agents` cut long folder names in a narrow chat | shown whole |

## Known and not fixed

- Voice: the default speech model probably returns nothing, because the released library can't read its new format yet (P2, waits for `sherpa-onnx`).
- `--headless` checks the key before the folder, so a wrong folder is reported as a missing key (P4).
- `/skills` finds nothing for Arabic words (P4).
