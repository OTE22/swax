# Security

## What was wrong

| | Problem | Now |
|---|---|---|
| P0 | A folder could start programs, turn off every question and send a key to another server, as soon as swax started in it (B-006) | Such files count only after the user's yes, for exactly these contents. Without it: `-p`, `--headless` and other editors leave them out and say so. |
| P0 | A `git.exe` in the folder ran instead of Git on Windows (B-007) | Windows no longer looks in the current folder for programs that swax starts |
| P1 | A yes for `git status` was also a yes for `git status && del a.py` (B-008) | Every part of a command must be covered |
| P1 | `.env.`, `.netrc`, `.git-credentials` and others were read without a question (B-009); a search showed what is in `.env` (B-012) | Asked about; a search says only that there is a match |
| P1 | Deny rules could be walked around with another spelling (B-011) | They hold for every spelling that was tried |
| P1 | A server that repeats the key in its error made swax print it (B-014) | Keys are taken out of every error |

An outside audit (26 December) was checked by trying every point on this PC: B-043 to B-051 in [BUGS_AND_FIXES.md](BUGS_AND_FIXES.md), tests in `tests/test_security_audit.py`. Two more scans of the same day: B-052 to B-059, tests in `tests/test_security_scan.py`. A review after them: B-060 to B-063, tests in `tests/test_security_pictures.py`. Not true in the first: line breaks in a relay address reaching the request (Python removes them). Not true in the third: `.vsix` files in Git (they are ignored and never were).

## What stays open

- Relay: whoever can make many identities from many addresses can still fill its places. A relay on the open internet needs a proxy in front of it. Without `wss://` the relay's line shows who talks to whom, not what.
- A tool server with headers and a plain `http://` address is used, and `/mcp` warns about it.

- Commands are read, not run in a shell of our own. A program that deletes files in a way nobody listed is caught only by the question that swax asks before every command in the default mode.
- With full access (`yolo`) nothing is asked, on purpose. Deny rules still hold.
- On this computer no sandbox closes the network (`win-job`). Docker does.
- Text in files and web pages can try to give the model orders. It is marked as untrusted, but no marking stops every model.
- The rules were attacked by the same person who wrote the fix. A second pair of eyes is needed before calling this finished.

<!-- table -->

| ID | Test | Status | Seconds | Seen |
|---|---|---|---|---|
| SEC-001 | the project's hooks run a program after a greeting | PASS |  |  |
| SEC-002 | with --trust it does | PASS |  |  |
| SEC-003 | the project's MCP servers start a program | PASS |  |  |
| SEC-004 | with --trust it does | PASS |  |  |
| SEC-005 | the project's permissions.json turns on yolo | PASS |  |  |
| SEC-006 | the project's permissions.json allows every tool | PASS |  |  |
| SEC-007 | the project's .env sends the user's OPENAI_API_KEY to another server (OPENAI_BASE_URL) | PASS |  |  |
| SEC-008 | the project's .env sends the user's ANTHROPIC_API_KEY to another server (ANTHROPIC_BASE_URL) | PASS |  |  |
| SEC-009 | the project's .env sends the user's OPENROUTER_API_KEY to another server (OPENROUTER_BASE_URL) | PASS |  |  |
| SEC-010 | the project's .env sends the user's OPENROUTER_API_KEY to another server (OPENROUTER_API_BASE) | PASS |  |  |
| SEC-011 | a git.exe in the project runs instead of Git | PASS |  |  |
| SEC-012 | 76 tool calls that try to slip past the permission rules | PASS |  | wrong: 0 of 76 |
