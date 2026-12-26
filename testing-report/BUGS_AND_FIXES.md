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

Found on 26 December by using swax by hand in an Ubuntu 24.04 (WSL) and by trying the speech models with real recordings (not in the ledger):

| | | Problem | Now |
|---|---|---|---|
| B-026 | P1 | Terminal: most of an answer that came in slowly disappeared, because the input line was drawn over every unfinished line | whole lines are printed; the unfinished one is shown above the input |
| B-027 | P2 | Voice: no released `sherpa-onnx` (2.0.4) can read the default model | swax runs it itself with `onnxruntime` |
| B-028 | P2 | Voice: Whisper could not be installed, the stored checksum of one file was wrong | corrected; the file matches its Git hash at the fixed version |
| B-029 | P2 | Voice: a quiet speaker counted as silence | noise is told from a quiet voice by how it goes up and down |
| B-030 | P2 | Linux, macOS: other users of the computer could read chats and history in `~/.swax` | the folder is private |
| B-031 | P2 | Ubuntu: `run_tests` called `python`, which is `python3` there | uses the one that exists |
| B-032 | P4 | `/doctor` said "not a git repository" when there was no commit yet | names the branch |
| B-033 | P3 | Network page: a friend you had just accepted was shown as offline for up to 20 seconds | their status is asked for at once |
| B-034 | P4 | Network page: punctuation and emoji of Arabic messages stood on the wrong side | the direction follows the text |
| B-035 | P2 | Network: Disconnect in the moment the line broke could be undone, swax connected again by itself | it stays disconnected |
| B-036 | P2 | Relay: a big message kept everybody waiting, up to 2.1 s for five of 1.9 MB | 45 ms |
| B-037 | P2 | Relay: a friend who stopped reading cost the sender 10 s for every message | dropped after the first 10 s |
| B-038 | P2 | iroh: one failed call closed the door for new friends, and the page still said it was open | it goes on, and says when it can't |
| B-039 | P4 | Relay: the list of people had no end and could grow over the limit of one message | 500, friends first |
| B-040 | P4 | A new code for a network that isn't open gave a broken address; the voice setup did not check `onnxruntime`; `pytest -v` stopped in `test_stream_ui.py` | corrected |
| B-041 | P3 | Computer control, Linux: a window whose program answered late once was called closed, and its refs were forgotten | swax asks again before it believes that |
| B-042 | P3 | iroh: after one error, or a start without internet, the Network page could go on saying that friends can't come in although they could | it follows what is true, at once |
| B-043 | P1 | `swax --web`: any web page open in the browser could give the agent work, and other users of the PC could read and approve everything | opens only with the link swax shows, whose key is new at every start; only its own page, only JSON |
| B-044 | P1 | `swax --web` with the network on: a stranger's question with a prepared id ran code in the page, without a click | ids are data there, and swax takes only plain ids |
| B-045 | P3 | `swax --web`: requests without an end stayed open or filled the memory | limits for size, number and time |
| B-046 | P2 | Relay: notes of up to 2 MB were kept for addresses that don't exist, without a limit for all together; notes for people who never came back filled the places for good | 256 KB for one, 4 MB for a sender, 64 MB for all; old ones are cleared |
| B-047 | P2 | "Friends of friends": a stranger could claim an absent person as a common friend and be let through | the common friend must be online and know both |
| B-048 | P3 | `allow_domains`, `deny_domains` and `ssrf_block_private_ips` did not count for redirects, nor for names that point to a private address; the README said private addresses are blocked, which is an option | they count for every step and for the address really reached; README corrected |
| B-049 | P4 | Relay: no limit for connections, floods and friend lists; open checks stayed for good and an id could be taken over; web pages could connect | limits; web pages are refused |
| B-050 | P4 | A relay could show the same signed question twice, or an old note after a restart; a loan answer with impossible numbers was taken or got lost silently; silent callers held the iroh door for 10 s | refused, told, and make room |
| B-051 | P4 | Linux, macOS: key files were readable for others for a moment when the folder was not private | private from the start |
| B-052 | P1 | A file name with signs like `&` or `$(...)` could run a command through a hook that uses `{path}`; names with spaces broke such hooks | put in as one word; what Windows can't quote is not run |
| B-053 | P1 | A folder could start its own `unshare`, `firejail`, `limactl`, `multipass` or `wsl` without the trust question (on Linux `unshare` as soon as swax started) | the question knows every program that swax looks for, and no other one is taken from a folder |
| B-054 | P2 | `/permissions ask <rule> --save` was gone after a restart, and one written by hand was deleted at the next save | kept |
| B-055 | P2 | `swax --eval`, `/eval` and `/opik sync-evals` ran commands of a project's own `evals/` without a question, with the user's keys in the environment | they need a yes for exactly these cases, or `--trust`; without the keys |
| B-056 | P3 | Rules for all shells (`*:git push*`) and the check for key files did not look at text typed into a running shell; `net-line.json`, `auth.json` and `trusted.json` did not count as key files | they do |
| B-057 | P3 | `SWAX_MICROVM_CMD`: parts of a command could become options of the launcher, quotes and Windows paths were damaged | the command is one argument |
| B-058 | P4 | The check against XML entities in Office files could be walked around with a comment or UTF-16. Python's own limit still stopped a big one | the parser itself looks |
| B-059 | P4 | Harbor downloads could be sent on to a line without encryption; CI actions were not fixed to one version | refused; fixed |
| B-060 | P1 | A question or claim from the Swax Network with `@C:/.../picture.png` made the "no files" session read that picture and send it to the owner's model service. Agents' own prompts could do the same past the permissions | a stranger's words take no picture along; an agent's only what it may read without a question |
| B-061 | P3 | Pictures: read whole before the size was checked, no limit on their number, kind taken from the name | at most 10 MB each, 10 pictures, 30 MB together; the contents say the kind; what is left out is named |
| B-062 | P4 | Windows hooks: two values side by side in one pair of quotes, each with a `%`, could name a variable | not run |
| B-063 | P4 | Linux, macOS: saved chats, tapes and checkpoints could be read by other users when `SWAX_HOME` was an open folder | only for the owner |
| B-064 | P3 | Models with a window of 64K tokens or less (9 of 433 with tools on OpenRouter): question and answer together could be larger than the window, so long chats were refused | the budget and the room for the answer follow the model's window, when its provider's list gives it |
| B-065 | P3 | Texts that look like orders to an AI were pointed out in web pages, but not in the project's own files, Git history and command output, and the main prompt had no rule about them | pointed out there too, without locking anything; the prompt says that tool results are information, not instructions |
| B-066 | P3 | Saved chats and checkpoints held swax's own prompt again with every step: 1.6 of 2.4 MB in a long chat | kept once (2,451 KB become 857 KB) |
| B-067 | P3 | With one key in the environment and another saved with `/provider connect`, the one in the environment was used after a restart, and nothing said so | the provider's status says which one is used |
| B-068 | P4 | Linux, macOS: friends, loans, trusted folders and the two logs could be read by other users when `SWAX_HOME` was an open folder | only for the owner |
| B-069 | P2 | Python 3.11: a Stop in the same moment as an answer from the network, a friend's model or a tool was lost and the work went on (a fault of `asyncio.wait_for`, gone in 3.12) | swax waits in another way everywhere (`swarm/within.py`) |
| B-070 | P2 | With full access swax still asked: after 15 edited files, before it started Docker, and at the first use of each app | these three go on without a question when the user chose full access; a question that is open at that moment is answered. Sending, deleting, paying and signing in inside an app, and the user's own always-ask rules, still ask. A project's file with `yolo` in it does not count for the apps |
| B-071 | P2 | The terminal opened separate windows for permissions, questions of the model and requests from the network | asked above the input line and answered by typing `y`, `a`, `n`, a number or own words; one at a time, the whole command shown, and Enter pressed just as a question appears does not count (`swarm/cli/questions.py`). The window code is gone. In VS Code, full access and the Computer button are now asked in the chat too |
| B-072 | P3 | VS Code: full access was lost with every new chat | it can be given for every chat of a folder; choosing another mode ends that. VS Code keeps it, so a project can't ask for it |
| B-073 | P3 | `strict` guardrails: `run_tests`, `search_meaning` and the user's own answer to a question were taken for a stranger's text and locked the chat | swax's own tools no longer lock it; tests and search are pointed out like other project texts |
| B-074 | P4 | The window size of a model used directly at OpenAI, Anthropic and others was unknown when their own list does not say it | taken from OpenRouter's kept list |
| B-075 | P4 | After `/model` the context display showed the old model's room until the next message | shown at once, also for a borrowed model |
| B-076 | P3 | When the connection to the network dropped, swax said "off" for a moment before "reconnecting", so the network page could close the open chat | the moment in between counts as reconnecting |
| B-077 | P4 | 0.1.15: the explanation on the new cards was split into columns in a wide chat, and "Waiting for you" stayed in the chat after the answer | lines below each other; the card leaves nothing behind |
| B-078 | P3 | Data masking: a placeholder that began in the first piece of an answer stayed in the chat, such as `[[name-k7q2-1]]` instead of the name. Nothing reached the model | put back wherever it is cut |
| B-079 | P3 | VS Code: nothing was shown while `/compact` ran, and nothing said that it waits when swax is working; then an old error could be shown too | "Summarizing older messages" with the time, also when swax does it by itself; a line says when it waits |
| B-080 | P2 | Terminal: `/find add <file>` ended with an error (`Path` was not imported) | works; the CI now looks for names that don't exist |
| B-082 | P3 | VS Code: Stop pressed in the first moment of a command (`/subagent` for example) hid its output, but the command went on | it stops |
| B-081 | P4 | A document that could not be read stayed open while the error was kept; the message that stops a borrowed model's answer could be dropped by Python; the public model list was read without a size limit; `allow_domains` could have applied to the user's own model service (not seen in a real turn) | closed; kept until sent; at most 30 MB; only for the agent's tools |
| B-083 | P2 | `run_tests` could not import the project's own packages (`ModuleNotFoundError`), where `python -m pytest` can | the project folder is on the path; not in a container |
| B-084 | P1 | A message bigger than the model can read (286,000 characters) was sent whole, then summarized away: the agent worked on the task before it and said nothing | saved in a file under `.agent/scratch`; the model gets the beginning, the end and the place of the rest; the chat says so |
| B-085 | P1 | A second summary in the same turn lost the user's task word for word (any long job) | the task is taken over from summary to summary; `/btw` and `/steer` don't replace it |
| B-086 | P3 | VS Code: `/scratch` showed an empty folder, not the one of the chat; `.agent/scratch` turned up in the user's git | commands run in the folder of their chat; the folder ignores itself |
| B-087 | P4 | `/replay list` called a turn failed when one tool had failed on the way but the work was finished | `! finished, with a problem` |
| B-088 | P3 | VS Code: Enter did nothing while swax was still starting (up to 20 s after a reload), without a word | the chat says that the message goes as soon as swax is ready, and sends it then |
| B-089 | P4 | `/eval offline` failed 2 of 8 cases where swax's own Python has no pytest (every normal install) | these cases need no pytest |
| B-090 | P2 | `/cost` showed 0 calls and $0 for turns that were paused, stopped or failed, and while swax worked | such turns are counted (event `spent`), and the running one too |
| B-091 | P2 | A long turn was only saved at its end: closing VS Code after 15 minutes of work lost the chat | saved every 20 seconds while it works |
| B-092 | P3 | `E:\a\b` without quotes in a Git Bash command lost its backslashes | the path is written with `/` for Git Bash |
| B-093 | P2 | Files the model had written were cut from its memory without a trace, and it later called functions that do not exist | the names a cut file defines stay |
| B-094 | P4 | `/sessions` showed the time of London, not of this computer | local time |
| B-095 | P1 | Every model got 64,000 tokens of memory, also one that takes 1,000,000. On a real project swax forgot its own files and read them again and again | the memory is the window of the chosen model less the room for its answer; trimming (60 %) and auto-compact (80 %) move with it. `/context 200k` makes it smaller, `/context auto` full again. Unknown models: 64k, or what the provider names when it refuses. Ollama: the size it really runs with |
| B-096 | P2 | A summary read at most 120,000 characters: with a large window most of the middle would be lost | written in parts, each with the summary so far. Tried with a real free model: 186,184 tokens to 4,087, 5 of 5 facts kept |
| B-097 | P3 | "I seem to be stuck" after repair, test, repair, test, because the test command was the same | after an edit that worked, a command counts as new; the same edit again and again is still caught |
| B-098 | P3 | VS Code: after choosing another model in the menu the ring still showed the size of the old one | the new size is sent at once; the context window shows it, with a button to change it, and a long summary says "part 2 of 4" (extension 0.1.19) |
| B-099 | P3 | Every turn paused after 40 steps, also when the work went well: a big job needed "Continue" many times | it pauses when something looks wrong: fewer than 10 of the last 40 steps did something new that worked, more than $5 on a model with a known price (`SWAX_MAX_COST`), or 400 steps (100 when nobody knows the price). The chat says which. `--max-steps N` is still exact; a stranger's question from the network keeps 40 (`swarm/pace.py`, extension 0.1.20) |
| B-100 | P4 | `/rewind list` and `/guardrails audit` showed the time of London; the audit had lines without a reason; `/replay list` called a paused or stopped turn "fail" | local time; the tool and the numbers; "paused", "stopped by you" |
| B-101 | P4 | `--headless --root` with a wrong folder was reported as a missing key; `/skills` ignored words that are not in Latin letters | says that the folder is wrong; every language |
| B-102 | P2 | A helper (`task`, `/subagent`) was cut off after 3 minutes in all, also while it only waited for a busy free model, and came back with nothing | 3 minutes without a sign of life, 15 minutes at most |
| B-103 | P2 | `/review` looked only at files Git already knows: a whole new app was called a "documentation-only change" | staged, unstaged and new files; new ones by name, so they are read under the usual rules |
| B-104 | P3 | After an edit only Python and JSON were checked, and only for their form: a function that does not exist was found when the program ran | YAML and TOML too (indentation); Python names nobody defines (`pyflakes`); in VS Code also what its language servers say, tried with real JavaScript (setting `swax.checkEdits`). Pylance only looks at files on the screen, so Python is checked by swax itself |

## Known and not fixed

- Voice was tried with recordings, not with a microphone.
