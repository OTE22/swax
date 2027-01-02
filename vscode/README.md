# swax for VS Code

**A coding agent next to your code.** You describe a task. swax reads the project, shows you each change before it makes it, runs the tests, and tells you what really happened.

![Two tests fail: swax finds the cause, asks before each edit, and the tests pass](https://raw.githubusercontent.com/OTE22/swax/main/docs/images/demo.gif)

[Build an app with swax](https://github.com/OTE22/swax/blob/main/docs/getting-started.md) · [All guides](https://github.com/OTE22/swax/blob/main/docs/README.md) · [Every command](https://github.com/OTE22/swax/blob/main/docs/commands.md)

## Start

1. Install swax: `npm install -g @ote22/swax`, and [the extension](#build)
2. Open a folder and click the swax icon in the side bar, or press `Alt+Shift+S`.
3. No API key yet? The panel offers to set one up. Free models and models on your own computer work too.
4. Write what you want, or click one of the suggestions.

![The start screen of swax next to your code](https://raw.githubusercontent.com/OTE22/swax/main/docs/images/vscode-start.png)

## What you get

| | |
|---|---|
| ![A change with Allow and Deny](https://raw.githubusercontent.com/OTE22/swax/main/docs/images/ask-before-edit.png) | ![What the model gets instead of personal data](https://raw.githubusercontent.com/OTE22/swax/main/docs/images/masking.png) |
| **You see each change first.** `1` allows, `2` allows for the chat, `3` refuses | **Personal data can stay hidden.** The eye shows both sides |
| ![What fills the memory of the model](https://raw.githubusercontent.com/OTE22/swax/main/docs/images/context.png) | ![The list of commands](https://raw.githubusercontent.com/OTE22/swax/main/docs/images/commands-menu.png) |
| **You see where the tokens go.** Click the ring | **Every command of the terminal.** Type `/` |

<details>
<summary><b>Everything in one list</b></summary>

- **Diffs** in the chat as swax edits, with line numbers and colours. Open any of them in VS Code's own diff editor, or undo a file.
- **Tidy and checked before it runs**: each file swax writes goes through the formatter and the language servers of VS Code first (about 30 more languages through `/lsp`). What they find, swax repairs before it runs anything. Setting: `swax.checkEdits`.
- **Permissions**: see the exact edit or command, then press `1` to allow, `2` to allow for the chat, `3` to deny.
- **Thinking** shown live, then folded away.
- **Skills**: 82 come with swax (Python, FastAPI, React, databases, Docker, tests, CI, web research, web app design, web performance, API security, pen tests of your own app, PDF and more), and it also finds the ones you installed for Claude Code or Codex. Keep `~/.swax/skills/` lean (≤ 10 daily drivers) and place large libraries in `~/.agents/skills/` (0 upfront tokens, searched on demand). Run `/skills audit` to check prompt token cost, `/skills new` with `--fork` / `--paths` / `--manual` to scaffold lean skills, or `/skills docker` to search.
- **Sessions**: saved per folder and shared with swax in the terminal. Branch chats cleanly with `/fork [title] [--at N]`, search across transcripts with `/sessions search <query>`, and organize with `/sessions pin`, `archive`, `tag`, and `title`.
- **Context**: click the ring next to the send button to see what fills the model's memory, each with its percentage: messages, system tools, skills, MCP tools, system prompt, memory files and free space. Open a row to see what is in it. Instructions that MCP servers write themselves are not sent to the model.
- **Tokens**: in the same place, what was read, written and thought, and the estimated cost where the price is known.
- **Plan**, live command output, and a list of the files changed in the chat.
- **Any model** swax supports, with a searchable list and the free ones marked.
- **Search by meaning** over code, texts, chats, pictures, voice and video, on your own computer (optional download).
- **Speak instead of typing.** A speech model on your own computer (optional download) puts the text into the box, so you can check it first.
- **Prompt cache clock:** a countdown to when the next message costs full price again.
- **Every command of the terminal** works in the chat, with the same result: type `/`.
- **Live Interactive Artifacts** (`/artifact`): publish versioned HTML, Markdown (with diffs & checklists), SVG, offline Mermaid diagrams, and JSON dashboards with live SSE preview and sandboxed CSP isolation.
- **Two-Way Push Channels** (`/channels`): connect Fakechat, authenticated Webhooks, Telegram, or Claude-compatible MCP channel servers with sender-ID pairing and remote Permission Relay.
- **Lifecycle Hooks** (`/hooks`): `command`, `http`, `prompt`, `agent`, and `mcp_tool` handlers, conditional `if` rules, `once: true`, `PermissionRequest`, and `.claude/settings.json` support.
- **Agent Teams, Custom Subagents & Workflows** (`/team`, `/agents`, `/workflows`, `/peers`, `/bg`, `/pr`): parallel teammates with dependency-aware task queues, isolated worktrees, `@file` expansion, `ultrathink`, and forked skills.
- **Chats** are saved per folder and shared with swax in the terminal. Several can run at once.

</details>

## Handy

| | |
|---|---|
| `@` | mention a file |
| **Commands** next to the message box, or `swax: All Commands` | every command of swax in groups, with a search. Point at one to see how to write it |
| `/` | the same list while you type. `Tab` completes, and a space after the name shows how to use it |
| Select code | it is sent along with your message |
| `+` | add files (texts, code, CSV, JSON, Word `.docx`, Excel `.xlsx`, PowerPoint `.pptx`, PDF, SQLite databases), pictures, voice or video, or search everything. Pasting and dropping work too (hold `Shift` when you drop from the Explorer) |
| `Enter` while swax works | the message waits its turn. **Steer** tells swax now, **Edit** puts it back in the box, **Delete** drops it |
| Network icon | talk to friends' swax, ask their agents, or ask a group. *Invite someone* gives you a message to send; your friend pastes it under *I have an invitation*. It works over the internet or only on your own network |
| Screen icon or `/computer` | let swax use your apps, on or off |
| Shield icon (with count) or `/apps` | pre-authorize Mail, Excel, Web & MCP apps by role with read/write/send policies, or auto-detect your system defaults (`/apps wizard`) |
| Model name or `/list` | choose a model, with class and price |
| `/sandbox`, or the last line of the access menu | choose where commands run: on this computer or in Docker |
| Gauge icon or `/effort` | choose how hard the model thinks, for models that offer it |
| `/model` | see the full name of the model in use |
| `/provider` | connect, test or remove a model provider; keys go to the computer's key store |
| Eye icon or `/mask` | hide personal data from the model, and see what was hidden and how it comes back |
| Clock icon or `/cache` | choose how long the provider keeps the prompt (5 minutes or 1 hour) and see how much time is left |
| Microphone or `/voice` | speak a message: click to start and stop, or hold while you speak |
| `Shift+Tab` | switch between Ask first, Auto-edit and Plan |
| Shield icon or `/mode` | choose what swax may do without asking. **Full access** is for this chat or for every chat of the folder |
| `Esc` | stop |
| `Alt+↑` `Alt+↓` | jump between your messages |
| Pause after many steps | press **Continue**; the work so far is kept |
| Hover your message | copy it or use it again |
| Light bulb on an error | Fix with swax |

## Commands

swax runs a command in the chat with the same code as in the terminal, so both do the same. `/status --describe` explains a command.

- **While swax works** you can use most of them: `/btw` adds a note, `/steer` changes the direction, `/followup` waits for the end. `/resume`, `/rewind` and a few others need swax to be idle and say so.
- **The square** in a command's title stops it, the copy icon copies its output, and the **`×` close button** at the top-right dismisses any command card (or open `/` popup) cleanly. Re-running the same command (such as `/sessions` or `/status`) updates its existing card in place instead of stacking duplicates.
- **Helpers** (`/spawn`, `/to`, `/swarm`, `/team`, `/bg`) each write in a block of their own. A question of a helper says whose it is, and stays when your own turn ends.
- **A question can be answered from outside** as well: by a person whom you paired with `/channels … --relay`, or on the page of `/web start`. The first answer counts, and the chat says where it came from.
- **`/rewind`** brings files and chat back to a checkpoint. One is saved before every message.
- **Shown by VS Code itself:** `/list`, `/provider`, `/mode`, `/history`, `/find`, `/net`, `/effort`, `/sandbox`, `/apps`, `/apps wizard` and `/cache` open lists and pages instead of printing text. With other words, such as `/apps check excel.exe` or `/net status`, they print.
- **`/provider connect`** asks for the key in a hidden field. A key typed after the command is not shown, sent or kept.
- **`/exit`** closes swax. **Start swax** opens it again, with your chats.

## Effort

Many models can think before they answer. The gauge next to the model's name shows how hard, and a click changes it: more effort helps with difficult work, less is faster and cheaper. Each model has its own levels, and swax shows only those. A model without such a choice has no gauge.

swax remembers your choice for each model, also in the terminal (`/effort`), and uses it from the next message on. **Model's own choice** goes back to normal.

## Speaking and the cache clock

- **Microphone.** swax records, turns it into text on your computer and drops the recording; nothing is written to disk or sent out. The first click offers two speech models to download. Set `swax.voiceLanguage` if you always speak one language. Esc throws a recording away.
- **Clock.** Providers such as Anthropic can keep what the model has read, and reading it again costs much less. Putting it there costs a bit more for 5 minutes and about twice as much for 1 hour, so swax asks only when you choose it. The countdown appears only when the provider's answer says it used the cache and its lifetime is known. Some providers keep a cache by themselves without saying how long; then there is no countdown.

## Search by meaning

swax can download Google's [EmbeddingGemma 2](https://huggingface.co/google/embeddinggemma-2), a free model that puts text, code, pictures, voice and video into one space, where things about the same subject lie close together. It asks once when you first use it. You can also start it from **+**, put it in a folder on another drive, or pause it and go on later. It needs about 755 MB of disk.

- **You search** with `/find` or **+ → Search everything**: "the photo of the whiteboard", "where do we give money back". The button in its title bar searches with a picture, a recording or a video.
- **swax searches** by itself when it doesn't know the exact words, and for exact names it still uses its fast text search.
- **What you add with +** joins the project's space. Copies stay on your computer, next to the model; `/find forget` in the terminal deletes them.
- **It runs on your computer.** Searching sends nothing out. What swax finds and uses for its answer goes to the model you chose, like every file it reads.
- **Not searched:** files that git ignores, keys and passwords, and very large files. PDF and Office files can be added to a message, but the search by meaning does not look into them yet.
- **Voice and video:** swax finds what a recording is about and at which moment. It can't write down what is said.
- The first reading of a project takes a while and goes on in the background: on a laptop without a graphics card about half an hour for 160 code files, 6 seconds for a picture. Later only changes are read, and a search takes a fraction of a second.
- It always lists the nearest things, even when nothing really fits.

## swax asks when it is unsure

When the model doesn't know what you mean, or is stuck, it asks: a card with answers appears above the message box. Click one, press its number, or write your own answer in the message box. swax then goes on from where it was. **Skip** lets it choose by itself.

![A question with answers to click](https://raw.githubusercontent.com/OTE22/swax/main/docs/images/question.png)

It works with every model and every tool. Some models don't notice that they are stuck, so swax watches too: when a model does the same step again and again, or four steps in a row have failed, swax stops it and asks you what to do.

## Authorized Apps & Smart Discovery (`/apps`)

Instead of letting swax guess whether you use Outlook or Gmail — or letting it see all of your open windows — you can pre-authorize the exact apps it may connect to by role (`mail`, `spreadsheet`, `docs`, `chat`, `notes`, or any custom role):

- **First-run Smart Discovery:** The first time swax starts (or when you click **Auto-detect & authorize your apps** / run `/apps wizard`), it checks your OS default handlers (Windows `HKCU`, macOS LaunchServices, Linux `xdg-mime`), currently running work apps, and configured MCP servers **100% locally** (nothing is uploaded). Nothing is selected until you tick it (or click **Select Recommended** → **Authorize Selected**).
- **Strict Allowlist Privacy:** Once you authorize an app, Strict mode hides every unauthorized open window from the model and blocks opening unlisted apps — even in full-access (`yolo`) mode.
- **Per-App Policies:** Control **Read / Look**, **Write / Edit**, and **Send / Delete** independently on every card (with 1-click *Standard*, *Draft-only*, and *Read-only* presets). Sending, deleting, paying, and signing in can only be **Ask** or **Block** — never silently auto-sent.
- **Desktop + Web + MCP in one place:** Authorize desktop apps (`olk.exe`, `excel.exe`, `com.microsoft.excel`, `thunderbird`), browser domains (`mail.google.com`, `*.office.com`), or MCP connectors (which take priority over UI clicking), and dry-run any target in the **Policy Inspector** tab.

## Spending Caps, Smart Cost Router & Auto-Learned Memory (`/budget`, `/route`, `/memory`)

- **Hard Spending Guardrails (`/budget`):** Set per-turn, per-session, or daily USD caps (and token caps) that warn at 80% and pause cleanly before overspending — preserving all completed work. Settings live in `~/.swax/budget.json` and cannot be modified by the agent.
- **Smart Cost Router (`/route auto` | `/route eco`):** Runs routine turns on a fast/cheap/free model and automatically escalates mid-turn to your primary model if the task hits consecutive tool/test failures or exceeds the fast-step limit.
- **1-Click "Remember this rule?" & Episodic Error Memory (`/memory`):** When you correct swax ("Always use pnpm", "Never use && in PowerShell"), an inline **Remember this rule?** card appears in chat with **Save for project**, **Save globally**, and **Dismiss** buttons. Past error-to-fix recoveries are learned locally (`/memory episodes`) and recalled only when a matching error recurs.

## Per-Hunk Change Review & Verification Gates (`/changes`, `/gates`)

- **Per-File & Per-Hunk Review (`/changes`):** Expand any file in the **files changed** strip above the message box to inspect each diff hunk with line numbers and click **Undo hunk** to revert a single hunk while keeping every other edit in the file (CRLF/LF preserved, external edits never overwritten), or **Keep** to accept a file.
- **Mandatory Verification Gates (`/gates`):** Configure required lint, typecheck, test, or build commands in `.agent/gates.json` (`/gates init` or `/gates add`). After any code-editing turn, swax runs matching gates automatically, shows live pass/fail cards in chat, and repairs failures before declaring the turn done. Project gates never run in untrusted folders, and the model cannot edit `.agent/gates.json` or `~/.swax/gates.json`.

## Let swax use your apps

Press the screen icon next to the message box, then ask for something in an app: "Put these numbers in my open Excel sheet", "Fill in this form in Chrome, but don't send it". swax reads the window as text, clicks and types, and shows every step in the chat. **Stop** ends it at once, and so does **`Esc` pressed twice in any window**, so you can stop it while another app is in front.

- **It asks first:** the first time it uses an app in a chat (not with full access), and every time it is about to send, delete or pay, in every mode.
- **Off limits:** terminals, code editors, password apps, remote desktops, the system's security windows, and password fields.
- **You go first:** most steps need neither your mouse nor your keyboard. Where an app needs them, swax waits until you have stopped typing, and stops when you begin.
- **Off by default:** you turn it on for one window, and it is off again when swax starts anew. Friends on the Swax Network can never use it.
- **Signing in is yours:** swax asks before it types an address into a sign-in screen. For e-mail it looks for a page in your browser where you are signed in already.
- **It does not wait for ever:** while something loads, swax waits for the change. When nothing changes, it asks you instead of trying again and again.
- **Keep an eye on it:** swax finds the risky buttons by their names, in several languages. A button with an unusual name, or only a picture, may not be noticed.
- What it reads in an app goes to the model you chose. The eye icon hides personal data there too.
- Apps that give the system no text, such as many games, can't be read. Programs that run as administrator can't be used.

| System | What to know |
| --- | --- |
| Windows 10 and 11 | Works as it is. |
| macOS | The first time, macOS asks you to allow it: System Settings → Privacy & Security → Accessibility → turn on Visual Studio Code. |
| Linux with X.Org | Needs `at-spi2-core` (most desktops have it) and `libxtst6`. Start browsers anew after the first use, so that they show their pages. |
| Linux with Wayland | Reading, buttons and most fields work. For keys the desktop asks you once. Wayland lets no program move the mouse or see `Esc` in other windows, so use **Stop**. |

The Mac and Linux parts are new. They have been tested against a simulated system, not yet on a real Mac or Linux desktop, so please report what does not work.

## Privacy

The extension itself sends nothing anywhere and has no telemetry. The Swax Network is off until you connect on its page; you approve every answer that leaves, and messages between friends are encrypted. If you open your network for friends anywhere, public servers of iroh help both PCs to find each other: they see IP addresses, not messages. It talks only to the swax program on your computer, which sends your messages and the code it reads to the model provider you chose. API keys stay in swax and never pass through the extension.

### Hide personal data from the model

Press the eye next to the message box and choose **Hide it from the model**. While it is on, the model gets placeholders such as `[[email-k7q2-1]]` instead of the real values. You, your files and your commands keep the real values, and answers are shown with them. The number beside the eye says how many values were hidden in this chat. It is off until you turn it on, and the choice is kept for every chat and window.

- **Hidden:** names, phone numbers, addresses, birth dates, ID and passport numbers, e-mail addresses, bank cards, IBANs, passwords and API keys. swax finds them in what you type ("my name is ... and my id is ..."), in English, Arabic, French and a few other languages, and in tables, JSON, XML and code. What was hidden once stays hidden for the whole chat, wherever it stands.
- **Not hidden:** an unusual name that nothing introduces, and anything inside a picture. Look at the page once before you rely on it for important data.
- **Add your own:** the `swax.maskWords` setting takes names, project names and other words, and kinds of data: `ip`, `salary`, or `id` for every id. One entry may hold several, with commas between them.
- **Your tools get the real values.** A web search or an MCP server that the model uses with a placeholder receives the real value, so look at what it asks for.
- **See how it works:** the eye's menu opens a page with two sides, *On your computer* and *What the model has*. It shows your message, each file, what the tools read, and the model's answer before and after swax put the real values back. Point at a value to see its partner on the other side. **Hidden values** lists every placeholder with its real value.
- **Check a file first:** when you add a file, a line above the message box says what will be hidden. **Compare** shows both sides before anything is sent.
- That page stays on your computer. Its list is kept in memory only, and is gone when swax closes.
- What you sent before turning it on has already reached the model provider. Saved chats on your computer hold the real values.
- If it can't be turned on, for example because swax is too old, swax stops instead of sending your data unmasked.

## Build

```bash
node build.js                                  # makes swax-<version>.vsix
code --install-extension swax-<version>.vsix   # or: Extensions: Install from VSIX...
node --test test/                              # the tests
```

There are no dependencies. The extension is not in the Marketplace yet.
