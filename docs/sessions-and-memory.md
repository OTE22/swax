# Chats, memory and costs

[← All guides](README.md)

- [Go on with a chat](#go-on-with-a-chat)
- [Go back in time](#go-back-in-time)
- [Long chats](#long-chats)
- [Teach swax your project](#teach-swax-your-project)
- [Search by meaning](#search-by-meaning)
- [Costs](#costs)
- [Several windows in one folder](#several-windows-in-one-folder)
- [Where everything is kept](#where-everything-is-kept)

## Go on with a chat

Every chat is saved after each turn, per folder, and shared between the terminal and VS Code.

| From the shell | Inside swax | What it does |
|---|---|---|
| `swax -c` | `/resume latest` | Goes on with the last chat |
| `swax -r <id>` | `/resume` | Goes on with one you choose, by number, id or title |
| `swax -r <id> --fork` | `/fork [title]` | Makes a new branch; the old chat stays as it is |
| `swax --session <name>` | | Goes on with a chat of this name, or starts it |

```text
/fork [title] [--at N] [--from <id>]             branch at turn N
/sessions [--all]                                list them
/sessions search <words> [--all] [--archived]    search in titles, messages and tool results
/sessions pin <id>       unpin <id>              keep it at the top
/sessions archive <id>   unarchive <id>          hide it without deleting
/sessions tag <id> auth urgent                   then: /sessions --tag auth
/sessions title <id> New title
/sessions save [title]   delete <id>   paths
/export [--json] [file]                          write the chat to Markdown or JSON
```

`latest` and `-c` take the chat that was changed last, whether others are pinned or not.

## Go back in time

Before every message swax saves your files and the chat. It works with and without git.

| Type | What it does |
|---|---|
| `/rewind` | Shows the points |
| `/rewind diff <id>` | What has changed since then |
| `/rewind <id>` | Brings files and chat back |
| `/rewind save [label]` | Saves a point now |

## Long chats

<p><img src="images/context.png" alt="What fills the memory of the model" width="620"></p>

`/context` shows what fills the memory of the model. In VS Code, click the ring next to the send button. When it gets full, swax first shortens old tool results, then it summarizes older messages. `/compact` does it now.

**A file or a picture in your message:** `@report.pdf` or `@screenshot.png`. Up to 10 pictures of 10 MB each.

## Teach swax your project

- **`/init`** reads the project and writes a `SWAX.md` with what swax should know. `AGENTS.md` and `CLAUDE.md` are read too.
- **`/memory add <rule>`** (or `/remember`) adds a rule; `--global` makes it count everywhere. `/memory forget <number or text>` removes it.
- **When you correct it** ("Always use pnpm"), swax offers to remember that. Accept with one click in VS Code, or with `/memory accept`. It never saves anything silently, and refuses secrets and hidden instructions.
- **Errors it has solved:** `/memory episodes` shows pairs of an error and the fix that worked. The hint comes back only when the same error does, so it costs nothing otherwise.

## Search by meaning

`/find where is a lost connection opened again` searches code, texts, earlier chats, pictures, sound and video by what they are about, in any language. `/find @voice.m4a` looks for what a recording is about.

- **Optional.** `/find setup` downloads Google's EmbeddingGemma 2 (about 600 MB). `/find setup E:\models` puts it on another drive. A download that was cut off goes on where it stopped.
- **On your computer.** Files that git ignores, keys and passwords are never read.
- **The first reading takes time** and goes on in the background: on a laptop without a graphics card about half an hour for 160 code files, and 6 seconds for a picture. Later only changes are read, and a search takes a fraction of a second.
- While it is on, swax uses it too. For exact names it keeps using its fast text search.

## Costs

| Type | What it does |
|---|---|
| `/cost` | What you spent, what the cache saved, the prices, and how full the context is |
| `/budget turn 0.50` | A limit in dollars for one message. Also `session` and `daily` |
| `/budget tokens turn 150k` | A limit in tokens |
| `/budget daily off` | Takes a limit away |
| `/route auto` | Simple tasks on a cheaper model, see [Models](models.md#save-money-and-time) |

swax stops before it goes over the limit, and keeps the work so far. What helpers spend counts towards the message they work for. The day ends at midnight UTC. The limits are in `~/.swax/budget.json`, and swax itself can't change them, not even with full access.

Prices are estimates, and only there for models whose price is known.

## Several windows in one folder

Only one swax at a time writes a file, and none writes over what another one did without having seen it. `/rewind` leaves the files of other windows as they are; `/rewind <id> --all` takes them too. **The limit:** a shell command can't be held back. swax notices afterwards what it changed.

## Where everything is kept

Everything of yours is in `~/.swax` (another place: `SWAX_HOME`), whatever folder you work in.

| Place | What |
|---|---|
| `~/.swax/sessions/` | Your chats |
| `~/.swax/checkpoints/` | The points of `/rewind` |
| `~/.swax/memory/` | Rules for every project |
| `~/.swax/skills/`, `~/.swax/agents/` | Your own skills and helpers |
| `~/.swax/mcp.json`, `permissions.json`, `hooks.json` | Settings for every project |
| `~/.swax/config.json` | Your model |
| `<project>/.agent/` | The same kinds of settings, for one project |
| `<project>/.agent/scratch/` | Long outputs, pictures of pages, and safety copies |

Keys are not in there. They are in the [key store of your computer](models.md#connect-a-provider).
