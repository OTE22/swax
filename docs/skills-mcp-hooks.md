# Skills, MCP and hooks

[← All guides](README.md)

| | What it is | Example |
|---|---|---|
| **[Skill](#skills)** | Knowledge, loaded when it is needed | How to write a good Dockerfile |
| **[MCP server](#mcp-servers)** | New tools for the model | Your issue tracker, a database |
| **[Hook](#hooks)** | Something that always happens at a fixed moment | Run a formatter after each edit |
| **[Workflow](#your-own-commands)** | A command of your own | `/release-notes` |

## Skills

82 come with swax: Python, FastAPI, Django, React, Vue, Go, Rust, Java, databases, Docker, Kubernetes, tests, CI, web research, web app design, web performance, API security, pen tests of your own app, PDF and more. They work in the terminal and in VS Code, in the same format as in Claude Code.

When one fits your task, swax tells the model its name, and the text is loaded only when it is used. You can also start one yourself:

```text
/docker-patterns write a compose file
```

| Type | What it does |
|---|---|
| `/skills` | Lists them |
| `/skills docker` | Searches |
| `/skills new <name> <description>` | Starts a new one |
| `/skills add <name> [--project]` | Copies one, for you to change |
| `/skills off <name>`, `/skills off shipped` | Turns one off, or all that came with swax |
| `/skills audit` | Shows what they cost in tokens, and which are too long |

### Where skills come from

If two have the same name, the first place wins:

1. **Yours:** `~/.swax/skills/<name>/SKILL.md`
2. **The project's:** `.agent/skills`, `.claude/skills`, `.codex/skills`
3. **Your library:** `~/.agents/skills`, `~/.claude/skills`, `~/.codex/skills`. Read where they are, nothing is copied
4. **Those that come with swax**

swax also looks in `.skills` and `.agents/skills` of a project, and in `~/.agent/skills` and `~/.skills`. `INCLUDE_HOME_SKILLS=0` leaves out the skills of other programs.

### Keep them cheap

- **Few in `~/.swax/skills`:** 5 to 10 that you use every day. Their names are sent with every call (at most 1% of the context, about 2,000 tokens).
- **Many in `~/.agents/skills`:** they cost nothing until they are found with `/skills <words>` or by swax.
- **Short texts:** a `SKILL.md` of up to 150 lines or 4 KB. Put long tables into `references/`.
- **Settings at the top of the file:**

| Setting | What it does |
|---|---|
| `context: fork` | Runs in a helper, and only a summary comes back. Good for reviews and research. Goes well with `model: fast` and `allowed-tools:` |
| `paths: ["*.sql"]` | Costs nothing until such a file is touched |
| `disable-model-invocation: true` | Only you can start it, with `/name` |
| `` !`command` `` in the text | Puts the output of a command into the skill |

`/skills new` can set these for you: `--project`, `--fork`, `--manual`, `--agent A`, `--model M`, `--tools t1,t2`, `--paths "*.sql"`.

All but two of the skills that come with swax were written by others: [their authors and licenses](../swarm/bundled_skills/THIRD_PARTY.md).

## MCP servers

Put them into `~/.swax/mcp.json` for every project, or `.agent/mcp.json` for one:

```json
{
  "mcpServers": {
    "fs":   {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "."]},
    "docs": {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"}}
  }
}
```

Or while swax runs, without a restart: `/mcp`, `/mcp add <name> <address or command>`, `/mcp reconnect <name>`, `/mcp remove <name>`, `/mcp reload`.

A server that fails does not stop the others. Instructions that a server writes itself are not sent to the model.

## Hooks

A hook runs your command, a web address, a prompt, a helper or an MCP tool at a fixed moment:

| Moment | When |
|---|---|
| `PreToolUse`, `PostToolUse` | Before and after a tool |
| `PostEdit` | After an edit |
| `Stop` | When a turn ends |
| `PermissionRequest` | When swax asks you something |

`/hooks events` shows about 15 more. They are kept in `~/.swax/hooks.json` and `.agent/hooks.json`; those in `.claude/settings.json` work too.

- `/hooks` shows them. `/hooks add`, `/hooks test`, `/hooks off` and `/hooks reload` do what they say.
- `{path}` and the other placeholders are quoted by swax. Scripts can also read `SWAX_HOOK_PATH`, and JSON on stdin.
- Hooks of a project run only after [you trust it](safety.md#folders-from-other-people).

## Your own commands

`/workflows new <name> …` makes a command from a text, and `/workflows` lists them. See [/workflows](commands.md#workflows).
