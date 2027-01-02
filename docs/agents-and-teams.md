# Helpers and teams

[← All guides](README.md)

Which one do you need?

| You want | Use |
|---|---|
| something looked up, without filling your chat | [`/subagent`](#a-short-lived-helper) |
| one more job done next to this one | [`/bg`](#a-job-in-the-background) |
| several independent jobs at once | [`/swarm`](#several-jobs-at-once) |
| people with roles, who wait for each other | [`/team`](#a-team) |
| one big goal, from plan to tested result | [`/autopilot`](#one-goal-from-start-to-end) |

## A short-lived helper

swax often starts one by itself, for a search through many files or for noisy tests. You get only its report.

```text
/subagent where is authentication handled?
/subagent --verify run pytest tests/test_auth.py and report failures
/subagent --keep --model ollama:qwen3:8b map the API routes
```

A helper that explores can only read. One that verifies can also run commands. Both have your sandbox, your permissions and your guardrails, and a limit of 12 steps.

**Your own helpers** are Markdown files in `~/.swax/agents/` or `.agent/agents/`; those in `.claude/agents/` work too. `/agents` shows them, and `swax --agent <name>` starts as one.

## A job in the background

```text
/bg write tests for the login module
/bg list
/merge <name>
```

It works in its own copy of the project (a git worktree), so it does not get in your way. Nothing reaches your files until you merge.

## Several jobs at once

```text
/swarm audit auth | check performance | summarize API routes
/swarm --worktree api: add /health endpoint | tests: write health tests
```

With `--worktree`, each one has its own copy. Look first, then merge:

```text
/merge api --diff             see commits, open edits and the whole change
/merge api                    merge, then remove the copy and its branch
/merge tests --squash --keep  as one commit, and keep the branch
```

If a merge has conflicts, swax takes it back completely, and your project stays as it was.

**`swax --swarm`** makes your chat a coordinator that starts helpers by itself, up to 10 at a time.

**The board** is a shared list, so that nobody does the same work twice:

```text
/board
/board add Audit OAuth callbacks
/board post api-contract GET /v2/health returns {status: 'ok'}
/board clear
```

## A team

Teammates have a part of their own, tasks that can wait for each other, and plans that you approve.

```text
/team create docs
/team task Write the guide for volunteers
/team spawn writer --plan Own the guide      may only read until you agree
/team mail                                   shows the plan; then /team approve P-1a2b3c
/team shutdown writer all done
/team cleanup
```

## One goal, from start to end

```text
/autopilot --worktree Build a rate-limited /v2/upload endpoint with full tests
```

With `--verify-peers`, friends on the [Swax Network](network.md) also check the result.

## Who is doing what?

| Type | What it does |
|---|---|
| `/agents`, `/view` | Every agent, and what it does now |
| `/to <name> <message>` | Writes to one of them |
| `/rename desk` | Names this window |
| `/peers` | The other swax windows on this computer |
| `/peers send desk <message>` | Writes to one of them |
