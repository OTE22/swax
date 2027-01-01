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
| B-217 | P0 | swax did not start at all on Python 3.11 (a text form that only 3.12 reads, in `/init`), and GitHub's tests stopped at the first step since then | written in the old form; a test looks for this in every file |
| B-218 | P2 | `/changes revert 3` counted in the list of now, not in the one on the screen; `app.py` took the first of two files with that name | the number means the list shown last; several files of one name are all named |
| B-219 | P1 | `/gates`: entries written wrong were skipped without a word and lost at the next change; after a turn nothing was said when the gates could not run | each is named, the file is left alone, and the turn says it |
| B-220 | P1 | Settings saved with Notepad (a mark in front of the text) were not read: gates, hooks, MCP, and **deny rules of permissions.json** | read, also by the question whether a folder is trusted |
| B-221 | P2 | `/gates`: globs like `*.{js,ts}`, `src/` and `src` never matched, `src/*.py` matched sub-folders; names in other alphabets were refused; `"enabled": "no"` meant yes | a glob means what people mean by it |
| B-222 | P1 | `/budget turn 0.0000001` said "cap $0.00" and was no cap; a cap that could not be read was lost when another one was set; `reset-daily` said done when it was not; `/budget` did not show why all was stopped | refused, or said |
| B-223 | P1 | `/budget`: helpers that work at the same time each had the whole session or daily cap for themselves | what runs now is counted for all |
| B-224 | P1 | `/route pool add <paid model> --free`: counted as $0, so no spending cap could stop it, without a word (one click in the editor) | a warning in the terminal and on the model pool page |
| B-225 | P2 | `/route`: hard work in Arabic, Russian, Chinese, and stack traces of JavaScript, Java, Go and Rust went to the cheapest model; wrong pool entries vanished | goes to the strong model; wrong entries are named |
| B-226 | P1 | `/apps`: SQL in a list or an object, GraphQL mutations, HTTP DELETE, and names like `book_flight`, `run_command`, `grant_access` counted as harmless | asked every time |
| B-227 | P1 | `/apps`: what could not be saved counted all the same until the restart; two windows lost each other's apps; the first app after a restart did not turn strict mode on | saved or as before, one window after the other |
| B-228 | P2 | `/apps add mail mail.google.com` (without https://) became a desktop program, so the page stayed blocked; addresses with ü were refused | a web app; letters that only look alike are refused |
| B-229 | P1 | `/memory`: with long instruction files (SWAX.md, CLAUDE.md) the saved rules never reached the model, and of many rules the newest were cut | rules always get in, the newest first; the long files share the rest |
| B-230 | P1 | Learned repairs: the repair for one missing module or program was told for another one; passwords of commands (`--password x`, `-u a:b`) were saved | only for the same thing; removed |
| B-231 | P2 | `/memory`: a new rule stuck to the last line written by hand; forgetting a rule broke letters of other encodings; "forgotten" was said when it was not; the opposite of a saved rule was not offered; only English was understood | repaired; also French, German, Spanish, Italian, Portuguese, Russian and Arabic |
| B-232 | P1 | One very long line of output (a bundle, a picture as text) froze swax for minutes: the learned repairs and the gates looked through it with slow patterns. In 0.1.39 | the patterns are bounded, the middle of endless lines is left out |
| B-233 | P1 | `/review` sent the text of a `.env` that was renamed to another name, and of files that a deny rule keeps from the model | left out, and said |
| B-234 | P2 | `/review` in a folder of a bigger repository mixed in files from outside, with names the model could not open; one big lock file pushed the code out | only this folder; the small files get in first |
| B-235 | P2 | `/review`: nothing about merge conflicts, changes of line ends only, UTF-16 files and ignored files; "fatal: ..." without a common commit; "not a git repository" where git is not installed | each is said in plain words |
| B-236 | P1 | `/plan` could give back full access long after it was turned off: it kept the mode of the last `/plan`, not the one of just before (`/permissions plan`, the switch in the editor). Full access from a file in the project became the choice of the person after `/plan` twice | the mode of just before comes back, and no wider |
| B-237 | P2 | In plan mode an "always ask" rule for reading was skipped; a rule saved meanwhile made the next start read-only | asked; the mode before plan mode is saved |
| B-238 | P3 | `/plan exit`, `stop` and `help` went to the model as a goal; a goal that is a list (`- add login`) was refused | understood |
| B-239 | P2 | `/cost` said "caps: unlimited" when budget.json could not be read, while nothing could be spent | says so |
| B-240 | P2 | `/cost` counted a helper on a subscription or a free tier at the full price, `/budget` at $0; in the editor the same for the chat itself, and the cost shown there left helpers out | one count for all |
| B-241 | P3 | `/cost` rounded: a price of $0.0375 was $0.04, a small amount $0.0000; a resumed chat seemed to have cost nothing | the price as it is, "<$0.0001", "since this chat was opened" |
| B-242 | P1 | `/export README.md` wrote the chat over the person's own file without a word; it also wrote into `.git/hooks` and `.agent` | refused; `--force` for a file, never into `.git` or `.agent` |
| B-243 | P1 | `/export` put keys and passwords of the chat into a file of the project | hidden, as the guardrails do elsewhere, and said |
| B-244 | P2 | `/export`: two in one second were one file; half an emoji in the chat left an empty file; `a.json` got Markdown; backticks in a command broke the page | repaired |
| B-245 | P1 | While the checks of `/gates` ran after an answer, which can take minutes, no message was taken: `/followup` was refused and lost, `/steer` and `/btw` said that the turn was over | taken, shown by `/pending`, read when the checks are through or by the next try |
| B-246 | P1 | `/stop` did not end a check that was running, and what waited was started all the same | the check ends with all its processes, and what waited is dropped |
| B-247 | P2 | A `/steer` or `/btw` in the last moment of a turn was "queued" and then lost; in the editor it counted as sent when it was too late | read right after the answer; the editor sends it as usual |
| B-248 | P3 | A long pasted `/steer` filled the screen, several times; codes for the terminal in it were carried out | shown short, without the codes |
| B-249 | P1 | A typing mistake in `config.json`: the next `/model` or `/effort` erased all other settings without a word | the file is kept as `config.json.broken-<time>`, and that is said once |
| B-250 | P1 | Settings saved at the same moment, by two windows or threads, erased each other: of 12 only 1 was left | one after the other, with a lock; all are kept |
| B-251 | P2 | `config.json` can not be written: the model was changed, but the message was "/model failed: PermissionError" | says that the model is used now and could not be saved for the next start |
| B-252 | P3 | A model name copied with quotes, backticks, `<>` or a comma was not found; `/effort x-high`, `mid` and `reset` were not understood | understood; an effort that the model does not have is still refused |
| B-253 | P1 | `/list`: an answer without models ("busy") took the place of the kept list for a day, so almost all models and prices were gone | the old list stays, and that is said; an empty kept list is fetched again |
| B-254 | P1 | `/list` failed (AttributeError, ValueError) with a damaged kept list, or with one entry in it that is no model | a new list is fetched; only the bad entry is left out |
| B-255 | P2 | `/list` failed on a full disk; a list "from the future" (wrong clock) was never fetched again | shown all the same; fetched again |
| B-256 | P2 | Codes for the terminal in a model's name were carried out | taken out; an id with such codes is not listed |
| B-257 | P2 | `recent_models` or `disabled_providers` of the wrong kind in `config.json` made `/model` and `/list` fail | ignored |
| B-258 | P3 | `/list qwen` and `/list free qwen` were refused: only a class or a provider could be typed | searches in the names, also in the editor |
| B-259 | P1 | A typing mistake in `auth.json`: the next key that was saved made swax forget all other providers | the keys are found again in the computer's key store; the file is kept aside, and `/provider` says that there is a mistake |
| B-260 | P1 | Keys saved at the same moment, by two windows or threads: of 6 providers only 1 was left | one after the other, with a lock; all are kept |
| B-261 | P1 | `/provider disconnect` with an `auth.json` that can not be written: the key was deleted, the file still said that there is one, and the message was "PermissionError" | the key is put back, and that is said |
| B-262 | P2 | `/provider test` failed (MarkupError) when a message had brackets like `[/x]` in it | shown as it is |
| B-263 | P2 | `/provider usage`, `test` and `refresh` failed (AttributeError) with an answer of another shape | says that the answer can not be read |
| B-264 | P3 | `/provider disable` and `disconnect` did not say that the open chat goes on with a model of that provider; `/provider groq` was refused | says it; shows its status |
| B-265 | P1 | `/find`: a damaged index (crash, full disk) made every search in this project fail for good | the index is made anew |
| B-266 | P2 | A full disk while files were read: every search waited 25 seconds for files that nobody read | ends at once and says why |
| B-267 | P2 | One strange line of the engine made a search wait for 5 minutes | ignored |
| B-268 | P2 | Codes for the terminal in a file that was found were carried out | taken out |
| B-269 | P3 | `/find forget` began to delete before the engine had ended, and said "deleted" also when something was left; `/find add <folder>` gave a raw error | waits; says what is left; says that it is a folder |
| B-270 | P1 | A language server that answers something odd (a fault without a place, a text instead of a list) made the edit of the file fail; its thread printed a traceback | only that answer is left out |
| B-271 | P2 | "Never start a program that lies in the project" looked at the folder swax was started in, not at the open project, when problems were asked for | looks at the open project |
| B-272 | P3 | `/lsp install [/x]` failed (MarkupError); "Downloading ..." was shown for a name that is none; `TypeScript` and `/lsp All` were not understood; the same server was fetched twice | shown as it is; the name is checked first; any case; once |
| B-273 | P1 | Codes for the terminal in anything that is shown (a file name, a commit, a description in a stranger's project, an answer of a model) were carried out: clear the screen, set the title, fill the clipboard | taken out at the one place where everything is printed, in the terminal and in the editor; the colours of swax stay |
| B-274 | P1 | A typing mistake in `skills.json`, or the mark that Notepad puts at its start: all skills that were turned off came back on, and the next `/skills off` erased the list | the mark is read; the file is kept aside and that is said; two windows at once lose nothing |
| B-275 | P2 | A skill that could not be read (UTF-16, no `---`) was left out without a word in `/skills` | says which file and why |
| B-276 | P2 | `/skills add` on a full disk left half a skill behind, which then counted as the whole one | taken away again |
| B-277 | P3 | `/skills off Tidy-Up` was not understood; `/skills add` of one that is turned off said that there is none; brackets in names were swallowed | any case; says how to turn it on; shown as they are |
| B-278 | P1 | `/compact` typed while the model gave its last answer said "queued" and was then forgotten; during the checks after an answer it changed the chat below the running turn | done right after the answer; a `/stop` drops it and says so; `/pending` and `/status` show it; the editor hears when it failed |
| B-279 | P2 | A size in `config.json` that makes no sense (-5, 0, true, 1e999) was used: no room for a conversation, or `/context` failed | not used; "200k" written by hand is understood |
| B-280 | P2 | `/context 9k` was accepted though the rules and tools alone take more | accepted, and it says so and from which size on there is room |
| B-281 | P3 | `/context 50k` without a model showed "ValueError: empty model name"; `LIMIT 100K` was not understood; "200k please" was said back as "200kplease" | says to choose a model; any case; what was typed |
| B-282 | P3 | `/tools` failed when a server had no error text or no target; codes for the terminal in a name bent the frame | both are shown properly |
| B-284 | P3 | The short view after `/compact` cut by lines, so one long message filled several screens | each line is shortened too; `/verbose` shows all |
| B-283 | P3 | `/stop` said that a running command "finishes first", though it is ended | says what happens |
| B-285 | P1 | One command file with a mistake (`description: [a`) broke `/workflows` and every command of one's own; files that could not be read were left out without a word | only that file is left out, and `/workflows` says which and why |
| B-286 | P2 | `$1` in a command of one's own turned `src\app.py` into `srcapp.py`, and "don't" broke the words | a backslash and an apostrophe are letters |
| B-287 | P2 | `/workflows fanout ../*` sent files outside the project to helpers; `**/*.js` read `node_modules` and `.git`; files after the 20th were left out without a word; one helper that failed lost the work of all; a stop ended only the helpers that worked, then the next ones began | stays in the project; such folders only when named; says how many are left; keeps the rest; a stop is for all |
| B-288 | P2 | `/autopilot` made one line out of the goal, so code lost its form; an odd history stopped it before it began | as it was typed; goes on and says that there is no checkpoint |
| B-289 | P2 | `/workflows new help` made a command that could never be used; `[draft] x` or `{a}` as a description was lost | refused with the reason; kept |
| B-290 | P2 | `/pr` asked a model when there was nothing to compare or no commit; took `main` for the base when there is none; a branch that only the server has was named in a way that git does not find | says so without a model; takes the main branch of the server or asks which; `origin/<name>` |
| B-291 | P2 | `/swarm` cut a task at every `|`, also in `code`, in "quotes" and in `a || b`, and made one line out of pasted code | only a `|` between tasks counts; the text stays as it was typed |
| B-292 | P3 | `/swarm C:\a\b.py: fix it` started a worker called "c" with the rest of the path; `--WORKTREE` was not understood | a drive is no name; any case |
| B-293 | P2 | After `/board clear` the numbers began again at T1, so an agent that still worked on the old T1 ended the new one | the numbers go on |
| B-294 | P0 | `/rewind` could delete files that were there before the checkpoint: one that was too large then, one beyond the 1,500 that are saved, one that was in use | a checkpoint notes what it left out; only files that are known to be new are removed |
| B-295 | P0 | A rewind could not be taken back, so work done since was gone; a wrong word was enough (`/rewind e` took the first label with an e, `/rewind ""` the latest) | it first saves how things are and says how to go back; a word that fits several asks which one |
| B-296 | P1 | In a folder that is a link (a junction on Windows) a checkpoint and a rewind worked on files outside the project | links are not followed |
| B-297 | P1 | A full disk left half a checkpoint that looked whole; a chat that could not be read, or one file that could not be written, left a project that was half rewound | none is left; the chat is read first; the other files are done and the rest is named |
| B-298 | P2 | A checkpoint with a name (`/rewind save before-x`) was pushed out after 25 messages | the named ones are kept apart (25 of them) |
| B-299 | P3 | `/team task --after` made a task named "--after"; `--DELEGATE` and `/team shutdown API` were not understood; a broadcast to nobody was "delivered"; the role of a teammate lost its lines | says the usage; any case; says that nobody is there; as it was typed |
| B-300 | P1 | One typing mistake in `hooks.json` turned off all guards in it without a word, also those that were on a moment before | the mistake is told with its line (at the start, in `/hooks`, in the editor, headless); what was read before stays on |
| B-301 | P2 | A wrong event name, type, matcher or `if` was passed over in silence, and `/hooks add` even saved such a hook | told with the nearest event name; `/hooks add` refuses it |
| B-302 | P2 | `/hooks add` took the backslashes and quotes out of a command (`C:\tools\x.py` became `C:toolsx.py`) and took options of the command itself, as in `npm install --global` | the command is kept as typed; options count before it or at its end |
| B-303 | P2 | A hook with a limit of 1 second held swax for 12 seconds, and what it had started went on | the limit ends everything it started |
| B-304 | P2 | `/hooks remove 1` removed another hook when the file had been changed by hand; `/hooks add` wiped hooks it could not read | nothing is removed, the new list is shown; refuses |
| B-305 | P2 | `/web stop` failed with a TimeoutError as long as one connection stayed open without saying anything | connections are ended; it takes no time |
| B-306 | P2 | `/web` in a second swax window only said that the port is taken; `/web start ²` was an error of Python; each failed start went on listening | takes the next free port and says so; a plain message; nothing is left behind |
| B-307 | P2 | The web page did not say when swax was stopped, and a prompt that could not be sent was gone; a prompt to an unknown session was "ok" | a red line says it, and the text stays |
| B-308 | P3 | The web page opened empty, because the letters of an answer pushed out what had happened; a link to an older version of an artifact opened the newest | shows what happened before; opens that version |
| B-309 | P1 | Agents or windows that updated one artifact at the same moment overwrote each other: of 12 updates 1 was left | one after the other; all versions stay |
| B-310 | P1 | With a broken `meta.json` the artifact was gone from the list, and the next update wrote over version 1 | the index is made again from the versions that are there |
| B-311 | P2 | `/artifact export plan index.html` replaced a file of the user without a word | refuses, unless it is an earlier export of this artifact or `--force` is given |
| B-312 | P3 | `/artifact`: ids only in small letters; `std::vector` cut the title; a file in "quotes" was not found; a program was published as text; "Deleted" although it could not be deleted | any case, with the nearest name; fixed; says so |
| B-313 | P1 | A message from a channel could end its own frame (`</CHANNEL >`) or open one in the name of somebody else | no spelling of the tag gets through |
| B-314 | P2 | A program started as an `mcp` channel got all API keys of swax; only its parent was ended by `/channels stop` | only tokens of bots are passed on; everything it started is ended |
| B-315 | P2 | After a mistake in `allowlist.json` the next `/channels allow` wiped all lists; of 20 senders added at once 2 were left | the old file is kept and it is said; one after the other |
| B-316 | P2 | `/channels allow Demo anna` was for a channel that can't exist (names are small letters); `--port ²` was an error of Python; backslashes and quotes of `--cmd` and of a message were lost | any case; a plain message; as typed |
| B-317 | P2 | Telegram: a wrong token was "live" and failed in silence; an answer of more than 4,000 letters was cut | the token is tried first, trouble is shown in `/channels`; sent in parts |
| B-318 | P2 | `swax --channels fakechat` showed a link without its key, which nobody can open; a taken port and a silent caller were as with `/web` | the whole link; the next free port; ends at once |
| B-319 | P3 | Anybody could fill the list of people who wait to be paired | 20 for each channel |
| B-320 | P1 | `/bg stop` ended whatever program had the stored process number, also another one after a restart of the computer | the start time of the process is kept and compared; if it is not known, nothing is ended and it says so |
| B-321 | P1 | A detached agent (`/bg --detach`) started Python inside the project, so a `json.py` or `swarm.py` lying there was run in place of the real one | starts outside and goes to the project afterwards |
| B-322 | P2 | An agent that was done at once could lose its answer; `/bg stop` made "stopped" of "done"; on Linux and Mac the commands of an ended agent went on | its own words count; stays as it is; they end too |
| B-323 | P2 | `/bg` made one line out of pasted code; `--agent nope --detach` was "launched" | as typed; says which agents there are |
| B-324 | P2 | One broken record, or one removed in the same moment, broke `/bg list` and `/view`; an answer could send codes to the terminal from there | goes on with the others; codes are taken out |
| B-325 | P3 | `/agents list` was silent about files it could not use, and a wrong `permissionMode` gave the agent the rights of the user without a word | both are told |
| B-326 | P1 | One broken note in `~/.swax/peers` made `/peers` fail for all windows; a note that could not be read for a moment was deleted, so a live window was no longer found | broken ones are left out; only the note of a closed window is removed |
| B-327 | P1 | `/peers send` in the moment another window ended its turn: "Sent (skipped)", or sent and then refused. The message was lost | handed over again until the window has it, or an error |
| B-328 | P2 | More than 8,000 characters were cut off without a word; a message with many control characters was refused as "oversized" | not sent, and says so; room for all that is allowed |
| B-329 | P2 | After a restart of the computer another program with the same number counted as a swax window; two windows opened at once could get one name | start time is compared; the later one takes the next name |
| B-330 | P2 | The folder and the text of another window could send codes to the terminal, and the folder could end the frame that marks the text as coming from a peer | codes and line ends are taken out |
| B-331 | P2 | `/rename 日本` renamed the window to "swax"; a name that was taken or too long was changed without a word | refused; says why it is not as typed |
| B-332 | P2 | Two windows that waited for each other's answer stood still until the time ran out (5 minutes); a window that had just closed ended the turn of the model with an error | the second one is told not to wait; the model is told that it is gone |
| B-333 | P3 | An MCP channel that did not answer in time raised another kind of error than before, since the change to channels above | TimeoutError again, with the same words |
| B-334 | P1 | `/subagent --resume` of an agent that had worked in its own copy (`--worktree`) went on in the folder of the user when the copy was gone, with the right to change files | it gets a new copy; never the folder of the user |
| B-335 | P2 | `/subagent` and `/to` made one line of pasted code, and `/to scout` with the task on the next line looked for an agent called "scout fix …" | as typed |
| B-336 | P2 | An agent that does not exist was shown as a report of a subagent, and `--keep` put it in the conversation | says what was meant; nothing is kept |
| B-337 | P2 | `--plan --verify`, `--resume` with `--agent` or `--worktree`: one of them was left out without a word | asks to give one |
| B-338 | P2 | `/to scout /clear` sent "/clear" to the model of the agent; a task for a busy agent was "sent" and then refused; names had to be typed exactly | says what an agent takes, and what to do while it works; `@Scout` is scout |
| B-339 | P1 | `/borrow approve []` (also `/net approve []`, `/net accept-friend []`) said yes to whatever was waiting: an empty id fits every request | an id needs at least one letter; words too many are told |
| B-340 | P1 | Two swax windows wrote over each other's list of loans: what was lent in one of them was forgotten, so a friend could get more than the daily limit | both are put together, and the larger use counts |
| B-341 | P2 | A mistake in `loans.json`: the next loan wrote over the file. Or a wrong value in it broke `/borrow` | the file is kept aside, and nothing is lent until a limit is set again |
| B-342 | P2 | `/chat send` lost the draft when it was too long or the connection was down | the draft stays |
| B-343 | P3 | `/chat @sam` with the message on the next line looked for a friend with that name; "[bold]" in a message that was not sent disappeared from the note about it; `/borrow sam` only showed the usage | as typed; shown as it is; "Did you mean /borrow @sam?" |
| B-344 | P2 | `/net council` took its options out of the middle of the question ("what does --save do?" saved a skill), made one line of pasted code, and sent an unknown option to other people as part of the question | options come first; the question stays as typed; an unknown one is told |
| B-345 | P2 | `/net unfriend @a @b`, `/net block …`, `/net discoverable on please`, `/net decline id1 id2`: the first was done, the rest left out without a word | nothing is done; says what it did not understand |
| B-346 | P3 | `/net verify-receipt` cut a path at the first space; `/net freinds` only showed the long usage; `/net status DND` was refused | whole path, also in quotes; "Did you mean"; any case |
| B-347 | P0 | `"allow": "bash:git*"` in permissions.json, a text in place of a list, was read letter by letter: its `*` allowed every tool without a question | one text is one rule; anything else is told and allows nothing |
| B-348 | P1 | One typing mistake in permissions.json (a comma too many, a comment) took all deny rules away without a word, also with full access | read as it is meant; in a broken file the deny and ask rules are still found, and the user is told |
| B-349 | P1 | Deny rules in the style of Claude Code (`Bash(git push *)`, `Read(./.env)`) were taken and did nothing; a rule for a tool that does not exist too | they work, in every shell; rules that can never apply are told once |
| B-350 | P1 | Saving a rule wrote the whole file again: notes in it, rules of another window and the allow rules of a folder that is not trusted were lost, and the rules for all projects were copied into it | only the new rule is added; a broken file is kept aside |
| B-351 | P1 | `git_diff` showed the model files that a deny rule keeps it from reading, and a changed `.env` | left out, and it says which; also when the file was moved |
| B-352 | P2 | A deny rule written in the file while swax runs counted only after the next start; there was no way to take a rule out; `/permissions` did not show the ask rules; `/permissions allow x --save` saved "x --save" | counts at once; `/permissions remove <rule>`; shown; right rule |
| B-353 | P3 | `"deny": null` in the file: swax did not start | starts |
| B-354 | P1 | keys with other names still reached every command: `OPENAI_KEY`, `PGPASSWORD`, `GITHUB_PAT`, `AWS_ACCESS_KEY_ID`, `DB_PASS`, `MYSQL_PWD`, `..._CONNECTION_STRING` | they are kept out; `MAX_TOKENS`, `PWD`, `GIT_ASKPASS` and the like stay |
| B-355 | P2 | Docker started by hand was not seen for 30 seconds by `/docker`, `/sandbox docker`, `/sandbox refresh` and the wait of `/docker start` | they ask Docker now |
| B-356 | P2 | in auto mode with an image, Docker that started later was never used, although swax had said so | it is seen before the next command |
| B-357 | P2 | a program that drives swax could set the image to `--privileged`, and `"allow_network": "false"` opened the network; half of a refused change stayed | refused, all or nothing; an image name that is an option never reaches Docker |
| B-358 | P3 | `/sandbox image Node:22` and other names that Docker refuses were taken, and every command failed later | refused at once, with the right spelling |
| B-359 | P3 | `/sandbox net on` said "enabled" where nothing had been blocked; an image chosen for a sandbox on this PC had no effect and swax did not say so; `/sandbox off` did not say that commands then get the keys | said plainly |
| B-360 | P3 | `/sandbox gvisor` with Docker off: "not installed" | says that Docker is off |
| B-361 | P3 | a project folder with a colon in its name (Linux) could not be mounted in Docker | mounted |
| B-362 | P3 | misspelt modes only gave the usage; an unknown mode given by a program was taken for auto | "Did you mean"; refused |
| B-363 | P1 | `guardrails.json`: a number in quotes or `null` made every tool call fail; a mistake in the file or a misspelt key was silent, so "strict" was not strict | a wrong value does not count, the rest does, and swax says which, at the start and in `/guardrails`; comments are allowed |
| B-364 | P1 | `/guardrails strict` (or another profile) forgot the blocked sites, protected files and token limit of `guardrails.json` | they hold for every profile except `off` |
| B-365 | P1 | the file of a project replaced the sites and files that the person forbade everywhere, and its profile wiped out what the person had switched on | it can only add to them |
| B-366 | P1 | these keys went to the model and out by HTTP: GitLab, Hugging Face, Groq, npm, SendGrid, Slack app, `redis://:password@`, `postgresql+driver://`, encrypted and cut-off private keys | found |
| B-367 | P1 | a strict session that was locked after a trap could still send data out with `web_fetch`, an MCP server or an app, and move files | locked too; reading and asking go on |
| B-368 | P2 | `deny_domains: ["evil.com"]` let `www.evil.com` through; written as an address it blocked nothing | blocked |
| B-369 | P2 | `.env.example` could not be written | may be written, a real key in it is still refused |
| B-370 | P2 | `a.py`, `./a.py` and the whole path counted as three files for the limit | one file |
| B-371 | P3 | a damaged line in the audit file ended `/guardrails audit` with an error; a key in a refused address was written into the audit | stands; left out |
| B-372 | P3 | `/guardrails off` did not say what is gone; `clear-taint` said "cleared" when nothing was locked; `test` lost line breaks and did not see hidden characters; no "Did you mean" | said, seen |
| B-373 | P1 | `/opik pull-failures <file>` overwrote any file of the person, also source code, and a suite that was improved by hand | only a suite is touched, and new cases are added to it |
| B-374 | P1 | `/eval --baseline <file>` with a missing file ran and told nothing of it (in a terminal too, with exit 0); a broken one lost the whole report at the end | told before anything runs |
| B-375 | P1 | `/eval offline`: a case without a script asked the real model | "not run", and it says why |
| B-376 | P1 | `/opik on <address>`: when that one did not answer, the chat went to another Opik that did | only to the one that was named |
| B-377 | P2 | `/opik on` with a wrong address ended the tracing that ran; `localhost:5173` was taken for the name of a project | it goes on, and swax says so; understood |
| B-378 | P2 | "Synced to Opik" although no trace had arrived | says how many are missing |
| B-379 | P2 | with `--trials` or several models the baseline saw only the last run of a case | a case counts as passed when it passed every time, for each model |
| B-380 | P2 | brackets in a case or a detail were lost or ended the report with an error; a case that ran out of time was "fail, 5 graders passed" | shown; the reason is there |
| B-381 | P2 | a mistake in a suite gave "Eval error: id"; a file saved by Notepad was not read; two cases of one name were mixed up | names the file, the case and the line; read; refused |
| B-382 | P3 | two runs in one second kept one report; a path with spaces, a case named `a/b`, `--limit ²`, `--models ,` failed or were misread; `/eval` showed nothing while it ran | right; shows the case it is at |
| B-383 | P3 | `/opik pull-failures` broke off at a score without a value, and left out traces of the same moment | takes them |
| B-384 | P0 | `/replay run` repeated the edits and commands of an old turn in the real project, with full access and without asking: newer work was overwritten | it works on a copy of the project that is deleted again; commands that could reach out of the copy are not run, and swax says so |
| B-385 | P1 | `/replay export-eval <id> <file>` overwrote any file; an exported case had the full addresses of the project in it, so running it wrote there | only a suite gets the case added; addresses are inside of the case's own folder; a suite of someone else is not trusted by it |
| B-386 | P2 | one damaged tape ended every `/replay`; a short id took the first tape that fits; `/replay run latest strct` ran with "standard"; a folder that was gone was made anew | left out; asks for more of it; refused; told |
| B-387 | P1 | `/update` showed the password in the address of a clone when git failed | taken out |
| B-388 | P2 | `/update --check` said "up to date" when git could not compare; `/update` said "updated cleanly" when nothing was new, and after `/update npm` although the swax that runs came with git | says what is true |
| B-389 | P3 | brackets in a commit ended `/update` with an error; `--method=git` was not known; no "Did you mean" in `/update` and `/replay` | right |
| B-390 | P1 | MCP: when a server went away in the middle of a call, swax sent the call again: an action (a mail, a payment) could be done twice. Also after an ordinary answer with words like "closed" or "connection" in it | only a tool that says it just reads is called again; else the model is told that it may have been done; an answer is an answer |
| B-391 | P1 | an MCP server "read" with a tool "file" became `read_file`: the free pass of swax's own tool counted for it, or every turn ended with a name conflict; `git` + `hub_push` and `git_hub` + `push` called the wrong server | own names for them (`mcp_read_file`, `git_hub_push_2`) |
| B-392 | P2 | MCP tool names with dots, slashes or over 64 characters were refused by providers, so the whole request failed | made into names all accept |
| B-393 | P2 | one wrong entry in `mcp.json` (a missing variable, a bad waiting time) took away all the other servers, and a damaged global file was passed over in silence | only that entry is left out, and `/mcp` says why |
| B-394 | P1 | `/mcp`, `/tools` and headless showed passwords, tokens and keys from the address or the command of a server | hidden |
| B-395 | P2 | hooks of the type `mcp_tool` never worked with a real server (a method was missing) | work |
| B-396 | P2 | a picture from an MCP tool came to the model as pages of bytes; links were dropped | short line; shown |
| B-397 | P2 | `/mcp reload` dropped servers added by hand or by the editor; a server that ended between two requests lost its tools for good; `/mcp` said nothing of switched-off servers and of folders that are not trusted | kept; started once more; told |
| B-398 | P3 | `/mcp add x ftp://…` started it as a program, `HTTPS://` too; words after an address were dropped in silence; errors were cut at 80 characters; no `/mcp list`, no "Did you mean" | right |
| B-399 | P1 | the same chat open in two windows: the one that saved last wrote over what was said in the other, without a word | the second one goes on in a chat of its own and says so; nothing is lost |
| B-400 | P1 | `/sessions delete login` deleted the first chat with "login" in its title, also one of another folder; archive, title, tag, pin, `/resume` and `/fork` took the first that fits | several that fit are listed and none is touched; to delete, a piece of a title is not enough |
| B-401 | P1 | a damaged chat file was written over by the next save, and was missing in the list in silence; damaged messages ended `/resume` with a page of errors | kept beside as `.damaged`; told; short message and the open chat stays |
| B-402 | P2 | a chat that could not be saved (full disk) was not told | told once, tried again after every turn |
| B-403 | P2 | `/sessions --all`: a row could mean the chat with the same ID in this folder, so the wrong one was deleted | a row means that very file |
| B-404 | P2 | a chat of another folder that is gone on with here lost its title and tags, and nobody said that it now works in this folder | kept; told |
| B-405 | P2 | the list stopped at 30 chats without saying so | "30 of 57 are shown", `--limit <n>` |
| B-406 | P2 | control codes in a title (pasted text, text of other windows) reached the terminal | taken out; titles at most 120 characters |
| B-407 | P3 | `/sessions delete` of the open chat did not say that the next message saves it again, and was possible while the agent works in it; a wrong `--tag` showed everything or nothing; `bug,ui` became one tag; no "Did you mean" | right |
| B-408 | P1 | after `/resume` the model still got the `plan.md`, the wishes to check and the errors of the chat before, at every request | each chat has its own; the plan is there again when one goes back |
| B-409 | P2 | a `plan.md` with one endless line (300,000 characters) went whole into every request; one in another encoding was left out in silence | at most 4,000 characters; read |
| B-410 | P2 | words of the model in the todo list could carry codes that clear or colour the terminal; 200 todos filled the screen | taken out; shown around the one in work |
| B-411 | P3 | `/scratch clear-plan` said "There is no plan.md" when the file was locked; `/resume "title"` in quotes found nothing; `/resume list` stopped at 30 in silence; `/clear` did not say how to get the old chat back | right |
| B-412 | P1 | editor: `/permissions yolo --help` and `/mode yolo …` with more words asked for full access; `/computer constructor` counted as "on" (a word every JavaScript object knows), and so did `/mask` and `/cache` | only the very word counts; else the help is shown |
| B-413 | P2 | editor: `/new fix the login`, `/clear all`, `/restart now` were done and the words after them were lost; `/verbose off` switched it on when it was off | nothing is done and it says so; on and off mean what they say |
| B-414 | P3 | two swax windows that took the same name in the same moment could both keep it: the start time decided who gives way, and on Windows with Python 3.11 that clock ticks only every 16 ms. Found by the full run on Python 3.11 | looking for a free name and registering it is one step under a lock, so no clock is needed |
| B-415 | P1 | a `<system>` tag in a point of the plan, in the notes or in a file that somebody else changed stopped every turn before the model was asked ("looks like a framework frame"); `&lt;system>` did the same | in swax's own block such a tag is written with another sign, in all spellings; other text stays as it is |
| B-416 | P2 | after Stop, a step of the next message was refused with "the user pressed Stop" as long as a slow app had not ended the stopped one. Found by GitHub on Linux | a new step waits for the stopped one to end, at most 10 seconds, and then says what is the matter |
| B-417 | P2 | `run_tests` did not say how many tests failed and passed: with `-q` pytest writes its last line without `====` | the line is found with and without it |
| B-418 | P2 | a reader of the change that wrote "PROBLEMS" and under it "none" sent the agent back to work for the word "none". Found with a free model | "none", "nothing", "no problems" are no point |
| B-419 | P2 | records of turns held the words and answers of the model with keys in them: only prompts, tools and events were cleaned | all text is cleaned |
| B-420 | P3 | the record of a turn was written at its end only, so the turns that crashed were the ones without a record | it is written while the turn runs, and says "cut off" afterwards |
| B-421 | P3 | the Computer button failed when Windows gave one "Unspecified error" at the first look. Seen once on GitHub | the first look is tried a second time |

## Known and not fixed

- Voice was tried with recordings, not with a microphone.
