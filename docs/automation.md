# Scripts, editors and the web page

[← All guides](README.md)

| You want | Use |
|---|---|
| one answer in the shell or a script | [`swax -p`](#one-question-one-answer) |
| a program that talks to swax for longer | [`swax --headless`](#from-a-program) |
| swax in Zed or another editor | [`swax --acp`](#in-another-editor) |
| to watch and allow in the browser | [`swax --web`](#in-the-browser) |
| to answer from your phone or a chat | [`/channels`](#from-outside) |

## One question, one answer

```bash
swax -p "what port does the web page use?"
git diff | swax -p "review this diff for security bugs"
swax -p "explain this project" --json
```

`-p` prints only the final answer, as plain text. With `--json` you get the answer, the model, tokens, seconds, the test result and the `session_id`.

**Go on with the same chat:**

```bash
swax -p "design the auth module" --session auth-work
swax -p "now write tests for it" -c                # the latest chat
swax -p "add rate limiting" -r auth-work --json    # one by name
swax -p "try it with Redis" -r auth-work --fork    # a new branch, the old one stays
```

**In CI,** choose what it may do, because nobody is there to answer: `--permissions`, `--sandbox`, and `SWAX_TRUST=1` if you trust the settings of the repository. `--max-steps N` limits the calls to the model.

## From a program

`swax --headless` reads JSON lines on stdin and writes events and replies as JSON lines on stdout. Each event has a number that only goes up, so none gets lost unnoticed. `--events` chooses the kinds you want, `--root` the folder.

## In another editor

`swax --acp` speaks the Agent Client Protocol (v1, JSON-RPC 2.0 over stdin and stdout), with live answers, permission questions and saved chats. For **Zed**:

```json
{
  "agent_servers": {
    "swax": { "command": "swax", "args": ["--acp", "--swarm"] }
  }
}
```

The [VS Code extension](../vscode/README.md) uses the same way.

## In the browser

```bash
swax --web            # or inside swax: /web start
```

Open the link that swax shows. You see every agent, the board and all events live, can write messages, and can allow or deny.

The page is only on your computer (`127.0.0.1:8787`, or `--web-port`). Its link holds a key that is new at every start, so that other web pages and other users of the computer stay out. Scripts send it as `X-Swax-Key`.

## From outside

`/channels start fakechat|webhook|telegram|mcp` lets people write to your chat from outside, after you have paired them with `/channels pair`. With `--relay` they can also answer swax's questions. The first answer counts, wherever it comes from.

## Everything on the command line

| Option | What it does |
|---|---|
| `swax [model]` | Starts, with another model if you name one |
| `-p`, `--json`, `-c`, `-r <id>`, `--fork`, `--session <name>` | See above |
| `--permissions <mode>`, `--yolo`, `--trust` | [What it may do](safety.md) |
| `--sandbox <name>`, `--guardrails <name>` | [Sandboxes and guardrails](safety.md#sandboxes) |
| `-w [name]` | Works in its own copy of the project |
| `--bg <task>` | Starts a job in the background and returns |
| `--swarm`, `--team <name>`, `--agent <name>` | [Helpers and teams](agents-and-teams.md) |
| `--net <name>`, `--relay` | [The Swax Network](network.md) |
| `--eval`, `--bench` | [Evals](evals.md), and how fast swax is on this computer |
| `--setup`, `--update`, `--check-update`, `--version` | Keys, updates, version |

`swax --help` shows all of them.
