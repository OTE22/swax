# Build an app with swax

A walk-through from an empty folder to a finished web app. It takes one evening, and uses most commands of swax once, where you would really need them. Every command and its options: [commands.md](commands.md).

The app is **Toolshed**, a tool library for a neighbourhood: people borrow drills and ladders, volunteers run the desk. We built it with a free model while writing this page. Your swax will write other code than ours, so your answers and numbers will differ.

- [1. Install swax](#1-install-swax)
- [2. Connect a model](#2-connect-a-model)
- [3. Ask for the whole app](#3-ask-for-the-whole-app)
- [4. Talk to swax while it works](#4-talk-to-swax-while-it-works)
- [5. Check what you got](#5-check-what-you-got)
- [6. Two jobs at the same time](#6-two-jobs-at-the-same-time)
- [7. Give it a goal and leave](#7-give-it-a-goal-and-leave)
- [8. Go back when something went wrong](#8-go-back-when-something-went-wrong)
- [9. Long chats](#9-long-chats)
- [10. Teach swax your project](#10-teach-swax-your-project)
- [11. Helpers and teams](#11-helpers-and-teams)
- [12. What swax may do](#12-what-swax-may-do)
- [13. Together with other people](#13-together-with-other-people)
- [14. Hand it over](#14-hand-it-over)
- [When something does not work](#when-something-does-not-work)

## 1. Install swax

You need Python 3.11 or newer, or Node.js 18 or newer, and `git`.

```bash
npm install -g @ote22/swax
```

Without Node.js: `uv tool install git+https://github.com/OTE22/swax.git`. More ways are in the [README](../README.md#install).

**In the terminal:** make a folder, go into it and type `swax`.

**In VS Code:** install the extension ([how](../vscode/README.md#build)), open the folder, and press `Alt+Shift+S`. The commands are the same in both. Type `/` to see them, or press **Commands** next to the message box.

![The start page of swax in VS Code, and the list of its commands](images/start-and-commands.png)

Then make the folder a git project, so that every step can be compared and taken back:

```bash
git init
```

## 2. Connect a model

```text
/provider connect
```

swax asks for the key in a hidden field, tests it, and lets you choose a model. The key goes into the key store of your computer, not into a file. OpenRouter and Google have free models. `/list free` shows them.

| Type | What for |
|---|---|
| `/model` | Which model is in use |
| `/list` | Choose another one |
| `/effort` | How hard it thinks, for models that offer the choice |
| `/doctor` | Is everything in place? Python, git, key, sandbox |

Free models have limits. When the provider says "too many requests", swax waits, shows for how long, and goes on by itself.

## 3. Ask for the whole app

Write it all in one message: what it is for, the rules, how it is started, and when it is done. The rules matter most. What you leave out, the model decides.

<details>
<summary><b>The message we sent</b> (copy it, or change it into your own app)</summary>

```text
Build "Toolshed", a web app for a neighbourhood tool library, complete and running. People borrow drills, ladders and saws; volunteers run the desk.

Technology: Python 3.11+ and its standard library only (http.server with threads, sqlite3, unittest). No packages, no build step. The interface is plain HTML, CSS and a little JavaScript that the server sends, and it must work on a phone.

Start it with: python -m toolshed --port 8123 --db toolshed.db   (the database is created with its tables on the first start; it listens on 127.0.0.1 only)

Rules:
1. Members: name, email (unique, upper and lower case count as the same), active or not.
2. Tools: name, category, daily late fee in whole cents, status "ok" or "repair".
3. Bookings: member, tool, start date, end date (YYYY-MM-DD, both days belong to the booking), at most 14 days, state: booked, out, returned, cancelled.
4. One tool can never have two bookings (booked or out) that share a day, also when many requests arrive at the same moment.
5. A member has at most 3 bookings that are booked or out. A member who is not active, or who owes 1000 cents or more, can't book. A tool in repair can't be booked.
6. Handing out: only a "booked" booking. Return: only an "out" booking; every day after the end date costs the late fee, added to what the member owes.
7. Every wrong request gets a clear message and the right status code, never a stack trace.

Pages: / shows the tools with search and whether each is free today, /tools/<id> shows a calendar of the month with the taken days and a form to book, /desk shows what goes out and comes back today and what is late, with buttons.

Structure: a package toolshed/ with separate files for the database, the rules, the web server and the pages; tests/ with unittest, including one where 20 threads try to book the same tool for the same days and exactly one succeeds. A README.md that says how to start and test it.

When you are done: run all tests, start the server, click through every page with every button and form, and fix what is wrong. Then stop the server.
```

</details>

Not sure what you want yet? `/plan <goal>` lets swax read and plan only, without changing a file. `/plan off` ends that.

swax asks before it runs a command. Read what it wants, then choose **Allow**, **Allow for this chat** or **Deny** (in the terminal `y`, `a`, `n`). To be asked less, see [step 12](#12-what-swax-may-do).

![Left: swax asks before it edits a file and shows the change. Right: what it may do by itself](images/question-and-modes.png)

## 4. Talk to swax while it works

You need not wait until it is done.

| Type | What happens |
|---|---|
| `/todos` | Its list: what is done, what comes next |
| `/btw volunteers are older people, use big buttons` | It gets the hint at its next step and goes on |
| `/steer stop, use whole cents, not decimals` | It changes course now |
| `/followup write a README section with all the rules` | It does this when it has finished |
| `/pending` | What is still waiting |
| `/stop` | Ends the work. What it has done so far stays |

In VS Code you can also just type: the message waits, and **Steer** hands it over at once.

## 5. Check what you got

```text
/diff --stat
/review
```

`/diff` shows what has changed, without asking the model. `/review` reads the change like a strict colleague. With a number, as in `/review HEAD~3`, it looks at the last commits. In our app it found a real fault: two people who press **Cancel** at the same moment could both succeed.

**Then use the app yourself, every page and every button.** Our tests were green, and still the calendar showed the wrong month and the booking form did not work: the tests had only checked the parts behind the pages. Take pictures of what looks wrong and show them to swax:

```text
Look at @pictures/tool.png  The calendar says November, but it is December. Find the cause, add a test, fix it, and look at the page again.
```

`@` adds a file to your message: pictures, code, PDF, Word, Excel, CSV, databases.

![The calendar before: the wrong month and a member number to type. After: the right month, the taken days in red, and names to choose from](images/calendar-before-after.png)

Look at it on a phone too, or make the window narrow. On ours the **Return** button was out of sight. One more message put that right:

![The desk page on a computer and on a phone](images/desk-page.png)

## 6. Two jobs at the same time

Each helper works in its own copy of the project, so they can't get in each other's way:

```text
/swarm --worktree rules: check e-mail addresses and fees strictly, with tests | cancel: only a "booked" booking can be cancelled, with tests
```

Look at each result before you take it over:

```text
/merge rules --diff
/merge rules
/merge cancel
```

Your own changes must be committed first; swax says so if they are not. When two changes touch the same lines, `/merge` stops and leaves your project as it was.

## 7. Give it a goal and leave

```text
/autopilot Cancel, hand out and return must be safe when two people press at once. Prove it with 10 threads each.
```

swax plans, builds, tests and checks its own work, and tells you at the end what it did and what is still open. It still asks before it runs a command that you have not allowed.

For something small beside your chat, use `/bg add a CSV export to the monthly report`. `/bg list` shows how it is going, and `/merge` takes it over.

## 8. Go back when something went wrong

swax saves your files and the chat before every message.

```text
/rewind list
/rewind diff cp-035108-ce822c
/rewind cp-035108-ce822c
```

The second line shows what would change, the third goes back. `/rewind save before the big change` makes a point with a name.

## 9. Long chats

| Type | What for |
|---|---|
| `/context` | How full the memory of the model is, and with what |
| `/compact keep the API rules` | Sums up the older part. Your own requests and the list of changed files are always kept |
| `/cost` | Tokens, and money where the price is known |
| `/resume` | Open an earlier chat. In VS Code also the clock icon |
| `/fork --at 3 Try Redis` | Branch the chat (optionally from an earlier turn) into a new independent session without touching the original |
| `/sessions search wal crc32` | Full-text search across saved chat transcripts (`--all` across all folders, `--tag` to filter) |
| `/sessions pin 1` / `archive` / `tag` | Pin important chats to the top, archive finished ones out of the way, or tag them with `#labels` |
| `/export` | Save the chat as a Markdown file |
| `/find where do we handle two people pressing cancel` | Search by meaning in code, texts and earlier chats (an optional download) |

You can leave `/compact` to swax: it does it by itself when the memory is 80 % full.

## 10. Teach swax your project

```text
/init
/memory add Money is always stored in whole cents
```

`/init` writes `SWAX.md`: how the project is built, started and tested. `/memory add` keeps a rule. swax reads both in every chat of this folder.

**Your own command**, for something you ask again and again:

```text
/workflows new overdue --project List every booking that is late today: member, tool, days late, amount. Read toolshed.db without changing it.
/overdue 2026-12
```

What you type after the name is handed over. The text is in `.agent/commands/overdue.md`, where you can change it.

**Skills** are longer instructions that swax loads when they fit. `/skills docker` searches the 82 that come with it, and `/skills audit` shows how many upfront tokens your skills cost. For maximum efficiency with minimal tokens: keep at most 5–10 daily-driver skills in `~/.swax/skills/`, place larger/specialized libraries in `~/.agents/skills/` (**0 upfront tokens**, still searchable), keep `SKILL.md` under ~150 lines with `${CLAUDE_SKILL_DIR}/references/` for deep docs, and use `/skills new <name> --project --fork --paths "src/**"` (or `--manual` for zero model-prompt cost) for heavy or domain-specific workflows.

**Hooks** run a program of yours at fixed moments, for example after each edit: `/hooks events` shows the moments, `/hooks test` tries one.

**More tools** come from MCP servers: `/mcp add <name> <command or address>`.

## 11. Helpers and teams

| Type | What happens |
|---|---|
| `/subagent where is the late fee calculated?` | A helper looks it up and reports. Your chat stays short |
| `/spawn scout` then `/to scout <question>` | A second swax that stays and remembers |
| `/agents` | Who is there, and what they are doing |
| `/team create docs` | A team with a shared list of tasks |

A team, from start to end:

```text
/team create docs
/team task Write docs/desk-guide.md for volunteers, at most 25 lines
/team task --after T1 Link it in README.md
/team spawn writer --plan Own the guide for volunteers
```

`writer` begins at once. Because of `--plan` it may only read until you agree. A line in your chat says when its plan is there:

```text
/team mail
/team approve P-1a2b3c
/merge writer
/team shutdown writer all done
/team cleanup
```

## 12. What swax may do

| Mode | It does by itself | It asks |
|---|---|---|
| `/mode default` | Reads | before every edit and command |
| `/mode auto-edit` | Reads and edits | before commands |
| `/mode plan` | Reads | changes nothing |
| `/mode yolo` | Everything in this folder | almost never. Only for a folder that you can afford to lose |

- `/permissions allow bash:python -m unittest*` allows one kind of command for good, `/permissions deny bash:git push*` forbids one.
- `/sandbox docker` runs the commands in a container that sees only this project and has no network. `/docker start` starts Docker first. `/sandbox os` goes back.
- `/guardrails` shows the checks on what comes in from web pages and tools, and on keys that would go out.
- Before a dangerous command, such as deleting a database, the question says **Careful** and why.
- The eye icon, or `/mask`, hides names, addresses and numbers from the model (VS Code).

**A folder from somebody else** can bring its own commands, hooks and rules. swax lists them and uses them only after your yes.

## 13. Together with other people

**Friends.** You both have swax and want to chat, or let your agents ask each other:

```text
you:     /net host anywhere
         /net on omar
         /net invite            shows one line to send to your friend
friend:  /net join …            pastes that line
         /chat @omar            then just type. You write back with /chat and their name
                                /chat off goes back to swax
```

`/net ask @omar <question>` asks one friend, `/net council <question>` asks several, who also check the first answer. You see what is sent, and nothing goes out before you say yes.

Out of tokens? `/borrow @omar 200k` asks a friend for some. They must agree, and keys are never shared.

**Away from your desk.** `/channels start telegram` or `/channels start fakechat` lets a person whom you have paired write to this chat. With `--relay` they can also answer swax's questions. `/web start` opens a page on your computer with everything that is going on, where you can allow or deny too. The first answer counts, wherever it comes from.

## 14. Hand it over

```text
/review
/pr main
```

`/pr` writes the summary for a pull request: what has changed, and how it was tested. It sends nothing. You commit and push yourself, or ask swax to do it.

## When something does not work

| You see | Do this |
|---|---|
| The model does not answer | `/provider test`, then `/list` and choose another one |
| "too many requests" | Wait, swax goes on by itself. Or choose another model |
| swax does the same thing again and again | `/stop`, then say what you see and what you expect |
| It says it is done, but it is not | Tell it what you did, what you saw, and add a picture with `@` |
| Edits you don't want | `/rewind list`, then `/rewind <id>` |
| Commands can't reach the network or a program | `/sandbox` shows where they run |
| Anything else | `/doctor`, and `/status` |

`/<command> --describe` explains any command, also while swax works.
