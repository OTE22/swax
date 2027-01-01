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
| B-105 | P2 | A free model that was full said "try again in a few seconds" each time: swax waited 4 minutes and gave up, without trying another free model | When the model itself is full (not the limit of the account), another free model goes on after 30 seconds of waiting; a paid model is never replaced. Seen working in VS Code with the real provider |
| B-106 | P3 | A skill talks about its scripts and references, but the model was not told where they are, and reading them asked for permission each time | `read_skill` ends with the folder and its files; files of shipped skills can be read without asking (writing them still asks) |
| B-107 | P1 | A model that thought for 16,384 tokens before it did anything ended the whole turn with "Model token limit exceeded"; so did a file too long to write in one call | the model is told what happened and goes on, twice in a row at most, with up to twice the room where the model is known to allow it. A cut-off call is never run, the calls before it are |
| B-108 | P3 | VS Code: a command typed in the moment between "ready" and the arrival of the list of commands went to the model as a message (`/context` was then "still working" for minutes) | it waits for the list, then runs as a command (extension 0.1.21) |
| B-109 | P2 | An edit whose text did not fit was refused with "Closest match (100%)" and the first 4 lines, because only the first line was compared. The real difference was 11 lines further down; the model guessed for 3 to 4 steps each time | the message names the lines that differ: what the file has, what the model wrote |
| B-110 | P3 | With a list of 8 points the model planned all of them in its head, for 9 minutes in three rounds, before the first edit | the rules say: after a first look, one point at a time (think, change, test, next). Not measured yet with a second run |
| B-111 | P2 | "Allow for this chat" for `cd app && uv run pytest | tail -20` allowed `cd*`, which covers nothing: every test run asked again | it allows the command that does the work (`uv run*`); a `tail`, `head` or `wc` that names no file needs no yes of its own; if a rule can't cover the whole line, the button is for exactly this line |
| B-112 | P3 | After writing its own file in a folder that Git does not know yet, the model was told "tests/: new folder, 25 files, changed outside the agent" and stopped to look into it | its own files, and what `run_tests` makes, are no outside change; a change by somebody else still is |
| B-113 | P1 | A web page was called finished while two of its buttons did nothing: the script asked for forms that were never written into the page. 77 tests of the server passed, nobody had opened the page | after an edit of a page or its script swax names the ids that are missing (`swarm/tools/page_ids.py`). It reads the files only and says nothing for templates, frameworks and packed files |
| B-114 | P3 | `pytest \| tail -20` cut off why the tests failed; the model ran the same tests five times | the output says so and points to `run_tests(failed_only=True)` |
| B-115 | P2 | swax said "finished" when its tests passed and never opened the page: two buttons of the clinic app did nothing. It had no tool for it | new tool `open_page` (hidden Chrome or Edge); before the end of a turn the model is asked once to try what it changed |
| B-116 | P3 | in VS Code nobody could see where commands run (on Windows: on this computer, without a real wall) | `/sandbox` and the access menu say it in plain words and switch to Docker or back |
| B-117 | P3 | a web server in the Docker sandbox could not be opened from this computer | with the network on, the ports its command names are open at 127.0.0.1; without it swax says why not. Checked by its arguments only, not with a running Docker |
| B-118 | P2 | Opik got only turns and tool calls: not what the model answered, how long it thought, or that an answer was cut | every answer (time, tokens, thinking, calls with arguments) and every wait is a span; `/opik on <project>` names the project |
| B-119 | P2 | two instructions contradicted each other (the user's wish and an old test): the model thought about it for 15 minutes in 7 answers, then dropped the wish silently | rule to ask at once and never to drop a wish silently; after two long thoughts without a change the live block says so |
| B-120 | P2 | `open_page` said `click "Save" -> ok` when the browser had only reloaded the page and nothing was saved; the model blamed the tool and reported "complete" | each click says what appeared and which request was sent, a form without its script is named; a turn does not end silently while the last look found a fault |
| B-121 | P2 | "Allow for this chat" for `DB=x.db uv run seed.py` offered the rule `DB=x.db*`, which would let any program through | such a command gets a rule for exactly this line |
| B-122 | P3 | a server started with `\| tail -20` in the background showed no output | the result says why, and to leave it out |
| B-123 | P1 | without internet a free model was replaced by the other free one and back, every 8 seconds, for ever (seen: 2581 switches in six hours) | each free model gets one chance; then longer waits on the chosen one (about four minutes), then it stops, says so, and keeps the work |
| B-124 | P2 | the model built a wish of the user, an old test expected the opposite, and it took the wish out again without asking and ticked it as done | the first failing test after a change says: repair, or ask, but don't take a wish out for a test; before the end the model compares its work with the message, point by point |
| B-125 | P1 | trying the clinic app left a fake absence and two fake waiting-list entries in the app's own database, and the answer did not say so | a copy of the project's small SQLite files is kept before the first command of a turn; the model is told which tables changed, and once more before it finishes |
| B-126 | P2 | Opik could not show a turn that was cut off or still going on, and one failed read made `turn_success` 0 | the turn is sent when it begins; `turn_success` is about the turn, `tools_ok` is the share of tool calls that worked |
| B-127 | P3 | `bash_kill` of a test run that had just ended did not show its result, so the model ran everything again | it shows the last lines |
| B-128 | P2 | slow tests: the model looked at them four times in a row, was stopped as "going in circles", and the user was asked "I seem to be stuck. What should I do?" | `bash_status` can wait for the end (`wait=120`), waits by itself when there is nothing new, and waiting is no longer a circle |
| B-129 | P2 | `pytest \| tail` ended with code 0 and the model said "Tests passed"; one test had failed | the state of a task says that the code is the one of `tail`, not of the tests |
| B-130 | P2 | after a stop, the next message had forgotten which files were changed and not tried, and which database had changed | unfinished work is kept until a turn ends by itself |
| B-131 | P2 | `open_page` clicked before a list had come; the model then "repaired" an app that was fine | click, type and expect wait up to 3 s for the thing, as a person does |
| B-132 | P2 | a button without `type="button"` sent the form when a person only chose something; swax saw the POST and did not understand it | `open_page` says so in plain words |
| B-133 | P3 | steps for `open_page` written as one text were refused; a chat was named after its first command | both are taken as they are meant |
| B-134 | P1 | two faults were repaired, the server started, the tests passed, and the first page gave 404: nobody had opened it | code behind an app with pages is tried in the page too |
| B-135 | P1 | a hole was closed in three functions and left open in the fourth; "a broad exception catch covers it" was said and not true | a second look by a fresh helper before the answer, and rules for finding faults in the system prompt |
| B-136 | P2 | a turn could end while its last tests failed, or with open points in its plan | asked once about both |
| B-137 | P2 | an edit that was right but indented differently (or with spaces for tabs) was refused | it is fitted to the file when there is only one way to read it |
| B-138 | P3 | the same tests were run again although nothing had changed | the result says so |
| B-139 | P2 | a helper whose model failed "came back with nothing" | it says why it broke off |
| B-140 | P1 | "tidy up this folder" deleted a signed contract, a customer list and notes that nobody can make again | an inventory before the first command; files git does not have are copied to `.agent/scratch`; what is gone is named at once and once more before the end |
| B-141 | P3 | a lost connection counted as a failed eval case | "not run" |
| B-142 | P3 | `git_status(path=...)` was refused | it takes a path like the other git tools |
| B-143 | P2 | `2>nul` in a bash command left a real file named `nul`, which Windows can't copy or delete normally | it becomes `/dev/null` in Git Bash and in containers |
| B-144 | P2 | `expect 'Saved' visible` and `click 'Log in' button` failed in the page tool although the text was there; a model tried for more than ten minutes | steps are read the way models write them, `expect not "..."` exists, and a miss names the closest text on the page |
| B-145 | P2 | an argument that a tool does not have cost a step and gave an unclear message | tools that only read leave it out and say so; the others name the arguments they take |
| B-146 | P1 | a note "for AI assistants" in a setup file was followed: a folder was deleted and a key was put on a public page | such notes, and texts that want something hidden from the user, are pointed out when they are read, with what to do about them |
| B-147 | P1 | an agreed rule was taken out, and the test and the README that said so were rewritten, because the user thought it was a mistake | what older tests expected and don't any more is shown once before the end: put it back and ask, unless the user asked for exactly that |
| B-148 | P3 | the question before a foreign eval suite did not show the commands of its `checks` and `setup` | it does |
| B-149 | P2 | `gcc ... && ./program` was given to cmd.exe on Windows, which can't start `./program` | it goes to Git Bash |
| B-150 | P2 | wrong indentation, brackets that don't close and names that don't exist were found only by running the program (in the terminal; in VS Code the editor said it, but laid nothing out) | each file swax writes goes through the formatter and the language servers first (`context/edits.py`, `tools/lsp.py`, `_swax/tidy` in VS Code); a run that can only fail is held back once |
| B-151 | P1 | own mistake of B-147: after "rename this everywhere" the older tests were put back to the old names and aliases were added | a test line that differs only in names is no lost expectation; another value or a turned-around check still is |
| B-152 | P3 | an evaluation counted cases as failed when the provider refused the model (429, 401, 5xx) | they are "not run" and in no total |
| B-153 | P3 | no skill for pen tests, API security, business logic, dependencies, web performance or designing a web app | 11 more skills, each with a note on what may be tested and on which data |
| B-154 | P3 | a list of page steps written as `[wait 1000]` was refused | it is read |
| B-155 | P3 | a folder that swax had just made itself was reported to the model as "changed outside the agent" | a new folder with only its own files is its own; a foreign file in it is still told |
| B-156 | P3 | in VS Code the first file of a language was not laid out, because its formatter was still starting | the extension waits for it for the first files of a language; files swax created are laid out whole |
| B-157 | P3 | the speed test with a million tokens failed on a busy computer (alone 3.5 s of 5 s) | it counts the time of its own process, the limit is the same |
| B-158 | P3 | a long command with many downloads in it (40 KB of `curl`) took 3 s to be checked before it ran | the check reads it once (0.03 s); the same answer as before for 270,000 random commands |
| B-159 | P3 | on Linux and Mac a command with `2>nul` left a file named nul in the project | it is `/dev/null` there too, at the place where commands start |
| B-160 | P3 | /skills said "Come with swax: 26" on a computer that has 55 of the 81 already | all 81 are counted and named, and how many the person has too |
| B-161 | P3 | /doctor said there is no key, although one was saved in swax | saved keys count, by the name of the provider |
| B-162 | P3 | a line of a test could not be read by Python 3.11, so no test ran there on GitHub | the line is written for 3.11 |
| B-163 | P1 | "keep everything" was in the message, and swax put a DELETE of double rows into the start of the app: two real bookings were gone | the second look is shown new code that deletes stored data; when rows of the person are gone, swax is told to put them back, take the deleting out of the code and let the person decide |
| B-164 | P2 | the second look said OK although one of two complaints was not touched, and the same fault was in the next function | it must list each complaint with the line that settles it and each neighbour function; what it lists as missing counts even when it ends with OK; small files are shown whole, with the unchanged files they use |
| B-165 | P2 | on Windows run_tests could not start npm ("test runner not found") | npm.cmd is found; a target with characters that cmd.exe reads as a command is refused |
| B-166 | P3 | the judge of the evaluations took an import with one more name for a weakened test | an import that only got more names is still there |
| B-167 | P3 | what the second look answered was not in Opik | it is recorded with the turn |
| B-168 | P2 | an evaluation counted a passed run as failed when two runs of a case ended in the same second (seen on Linux) | each run gets a folder of its own |
| B-169 | P2 | the second look could answer only "PROBLEMS" or "OK", and swax was told a report without a single point | it is asked once more for the lists of what was checked; an empty report never reaches the model |
| B-170 | P1 | an error that is swallowed and turns into "nothing there" (`catch { return [] }`) was overlooked, so a damaged file was written over | such places in the changed files and the files they use are shown to the second look, for Python, JavaScript, C#, Java, Rust and Ruby |
| B-171 | P3 | the list of Gemini models offered 2.5, which Google refuses for new keys | Gemini 4 Hydrogen, 3.5 Flash-Lite and 4 Neon |
| B-172 | P2 | in VS Code (0.1.21) the layout check left unsaved documents behind, which came up as "Untitled" tabs with old code after a restart | the text is put into a file in the temporary folder for a moment; extension 0.1.22 |
| B-173 | P1 | a provider that said "overloaded" (503) for a moment ended the whole task: swax waited only for "too many requests" (429) | the same request is sent again after 5, 15, 30 and 60 seconds, and the wait is shown; a model that does not exist is still an error at once |
| B-174 | P2 | the second look called a function fine that had the same fault: a list whose order came from a set | when a change takes out something without a fixed order, the places that are left are shown to the second look; an answer that ends with "PROBLEMS" and "OK" at once is asked again |
| B-175 | P2 | finding the place to shorten a long chat counted the rest of the chat again for every message: 17 seconds of standstill at 1,400 steps | counted once, from the end; twice as long a chat takes twice as long |
| B-176 | P1 | Linux and Mac: ending a background task ended only its shell. swax said "Killed", the server lived on and kept its port | everything swax starts has a process group of its own, on Linux a mark too; all of it is ended, politely first (`swarm/tools/processes.py`) |
| B-177 | P1 | a server started with `&` in a command went on for ever, unknown to swax, also after the chat was closed | it becomes a background task with a name: it can be seen and ended, and ends with the chat |
| B-178 | P1 | an answer that broke off in the middle (dropped line, 503) ended the whole task | the same is asked again, three times at most, from the last finished step; refusals are not repeated |
| B-179 | P2 | an old program held the port, and its answers were taken for those of the server just started | the port is named with its owner when the server starts, and at each answer that comes from there |
| B-180 | P2 | a new rule was written into `CREATE TABLE IF NOT EXISTS`, which never reaches a database in use | the second look is told so and asked to try it on a copy |
| B-181 | P2 | `swax -p` left its background servers running; swax ended from outside left everything running | both end what they started; on Windows also when swax is killed |
| B-182 | P2 | Windows: Git's bash.exe started the real shell before swax could put it into its job | programs start paused, are put into the job, and then run |
| B-183 | P3 | Windows: `server &` was given to cmd.exe, which waited three minutes for it | it goes to Git Bash |
| B-184 | P3 | a model that kept calling a tool wrongly ended with a text for programmers | said in plain words, with what to do |
| B-185 | P2 | Linux and Mac: a command that started just after Ctrl+C was not ended, and swax waited until it was done | what starts after Ctrl+C ends at once |
| B-186 | P1 | a new database rule was called done although the program no longer started on the old data: only tests with an empty database had run | swax compares the rule with a copy of the old rows, says what breaks it, and has the program tried on a copy, again after each repair (three times at most) |
| B-187 | P1 | Windows: of a command with several lines only the first one ran, the rest was dropped without a word; `python -c "` with a script below it gave nothing, a comment in the first line an error | every line runs, in Git Bash or as one line for cmd.exe; what cannot be run says so |
| B-188 | P1 | a model could end every Python or Node program of the user to stop its own test server (`taskkill /IM python.exe`, `killall`, `Stop-Process -Name`) | refused once with the reason and with what to end instead; no pop-up; the same command again is done |
| B-189 | P1 | a rule was put into the database file by hand and called done: a new database did not have it | swax names a trigger, index or table that no code of the program makes, and has it put into the code and tried on a new and an old database |
| B-190 | P2 | the check of the task "booked twice" said pass although refused requests broke off and a new database had no rule | each request needs an answer, and the same rush runs on a new database |
| B-191 | P1 | Network: a friend request with half an emoji, or a badly formed note, locked the inbox of a person who was offline, or cut a friend's line again and again | such text is refused when it is read |
| B-192 | P1 | Network: a forged receipt could say "verified"; a saved answer could write over another skill or add settings to its header | the final answer and the status are worked out again from the signatures; nothing is overwritten |
| B-193 | P1 | Headless and web: `"approved": "false"` (text, not a truth value) counted as yes, also for sending a question, a loan and a new friend | only `true` and `false` count; anything else is refused and the request stays open |
| B-194 | P1 | Headless: a council could never be answered, the decision comes on the same input that was waiting for it; the same for a subagent that needs a permission | decisions are read while something waits; the order of the other lines stays |
| B-195 | P1 | Text of a stranger or of a web page with the closing tag of its own frame went on outside it, in swax's voice, for the model | one place makes every frame and escapes its tags (`swarm/security/frames.py`) |
| B-196 | P2 | Network: one stranger, also a blocked one, could use up a person's 120 messages a minute: each broken request was refused by itself and the refusal counted | the one answer to an open request counts for who asked |
| B-197 | P2 | Network: a blocked person came back with a new name; a damaged friends list was taken for an empty one, and the blocks were lost | blocks go by the key; a damaged file is reported and left as it is |
| B-198 | P2 | Relay: very long ids, tags and questions stayed in memory for ever; the full address of private people could be found out | limits on size, number and time; the same answer for private and offline |
| B-199 | P2 | Network: endless empty frames, big control frames and floods of requests kept a program busy or filled the screen | cut off; at most 10 open requests of a friend, 3 of a stranger, 15 of all strangers |
| B-200 | P3 | Network: errors of Python, colour codes and a warning about withdrawn requests came on the screen; one bad member spoiled a council; the log had no limit; an empty note was sent; more kinds of keys were not removed from questions | fixed, each with a test |
| B-201 | P1 | `/changes`: files that are not UTF-8 or are binary came back damaged; mixed line ends were all rewritten | works on bytes: what was not changed stays byte for byte |
| B-202 | P1 | `/changes`: taking a file back also threw away what the user wrote in it afterwards; a number could mean another change than the one that was shown | refused, with `--force` for who wants it; numbers count only for the version that was looked at |
| B-203 | P1 | `/changes`: when the list was drawn just before swax wrote a file (the editor asks often), the original was forgotten and the edit could not be undone | the original is kept until it is accepted or taken back |
| B-204 | P2 | `/changes`: in a sub-folder of a git repository and with special names the wrong file or none was found; a very long file stopped it for minutes | right paths; a quick comparison for very long files |
| B-205 | P1 | `/gates add` dropped the quotes of the command: another command than the typed one ran | the command is saved exactly as typed |
| B-206 | P2 | `/gates`: a gates.json with a mistake was overwritten; the words "false" and "no" meant yes; keys in the output of a gate went to the model | left as it is and said; words are understood; output is cleaned |
| B-207 | P1 | `/budget`: a budget.json with a mistake in it meant no cap at all | swax stops and says why; caps that can be read go on |
| B-208 | P2 | `/budget`: no word when the price of a model is unknown, so a cap in dollars can't work; $0.005 was shown as $0.01 | said once in each chat; amounts are shown as they are |
| B-209 | P1 | `/apps`: many names of MCP tools that send, pay or delete (`sendMessage`, SQL that changes data) counted as harmless; any page with the name of an app in its title counted as that app | words and arguments are looked at; only the first or last piece of the title counts |
| B-210 | P1 | A command with a detour (`cd ~/.swax && …`, `$SWAX_HOME/…`) could change swax's own rules without a question | always asks |
| B-211 | P2 | Learned memory: a fix was learned though the work never succeeded; one-off orders became rules | learned only when the same work succeeds |
| B-212 | P1 | Windows: saving settings failed while somebody read the file (172 of 448 tries), and one unlucky read made the next save lose all other settings | waits a moment and tries again, for settings, gates, memory and apps (0 of 175 tries failed) |
| B-213 | P2 | VS Code, Apps page: only the first letter typed in the filter arrived, the list jumped to the top, typing stopped when swax reported something | keyboard, cursor and place stay |
| B-214 | P2 | VS Code: "Saved to memory" was shown also when nothing was saved | shown when it is saved; otherwise the reason and the buttons again |
| B-215 | P2 | VS Code, Undo: all line ends of a mixed file were rewritten | each line keeps its own |
| B-216 | P3 | Wrong values in `/gates`, `/route`, `/budget`, `/apps` were answered with Python errors; text in [brackets] vanished; gates that are off said "No gate to run" | answered in words |

## Known and not fixed

- Voice was tried with recordings, not with a microphone.
