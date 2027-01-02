<p align="center">
  <img src="docs/images/banner.png" alt="swax: a coding agent that tests its work and shows you the result" width="100%">
</p>

<p align="center">
  <a href="https://www.npmjs.com/package/@ote22/swax"><img src="https://img.shields.io/npm/v/@ote22/swax?color=f0b32e&label=npm" alt="Version on npm"></a>
  <a href="https://github.com/OTE22/swax/actions/workflows/ci.yml"><img src="https://github.com/OTE22/swax/actions/workflows/ci.yml/badge.svg" alt="Tests"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab" alt="Python 3.11 or newer">
  <img src="https://img.shields.io/badge/runs%20on-Windows%20%C2%B7%20macOS%20%C2%B7%20Linux-555" alt="Windows, macOS and Linux">
</p>

<p align="center">
  <a href="#install"><b>Install</b></a> ·
  <a href="#your-first-five-minutes"><b>First five minutes</b></a> ·
  <a href="#what-it-can-do"><b>What it can do</b></a> ·
  <a href="docs/README.md"><b>All guides</b></a> ·
  <a href="docs/commands.md"><b>Every command</b></a>
</p>

You describe a task. swax reads your project, changes the code, runs the tests, and tells you what really happened. It works in the terminal and in VS Code, with the model you choose.

![swax in VS Code: two tests fail, it finds the cause, asks before each edit, and the tests pass](docs/images/demo.gif)

## Install

You need **Node.js 18+** or **Python 3.11+**, and `git` is recommended.

```bash
npm install -g @ote22/swax
```

<details>
<summary><b>Other ways: uv, pipx, a one-line script, or from source</b></summary>

<br>

| With | Command |
|---|---|
| uv | `uv tool install git+https://github.com/OTE22/swax.git` |
| pipx | `pipx install git+https://github.com/OTE22/swax.git` |
| PowerShell on Windows | `irm https://raw.githubusercontent.com/OTE22/swax/main/scripts/install.ps1 \| iex` |
| macOS and Linux | `curl -fsSL https://raw.githubusercontent.com/OTE22/swax/main/scripts/install.sh \| bash` |
| Your own clone | `uv sync`, then `uv tool install --editable .` |

The npm package sets up its own Python environment with `uv`, or with a Python 3.11+ that is already there.

</details>

Update later with `swax --update`. Check your version with `swax --version`.

## Your first five minutes

**1. Open a project**

```bash
cd my-project
swax
```

**2. Connect a model.** On a fresh install swax asks by itself. Later:

```text
/provider connect
```

It asks for your key in a hidden field, tests it, and lets you pick a model. The key goes into the key store of your computer, not into a file. **It can cost nothing:** `/list free` shows free models, which need only a free key of their provider. `/list local` shows models on your own computer, without any key.

**3. Say what you want**

```text
Two tests fail. Find out why, fix the code, and run the tests again.
```

**4. Look at each change, and allow it.** `y` allows once, `a` until swax closes, `s` always in this project, `n` refuses.

**5. Changed your mind?** `/rewind` brings your files and the chat back to an earlier point. swax saves one before every message.

> **Want the full tour?** [Build an app with swax](docs/getting-started.md) goes from an empty folder to a finished web app.

## How it works

![One task, step by step: it reads the project, asks you, changes the files, checks the code, runs the tests, takes a second look, and answers](docs/images/how-it-works.png)

The line with the test result comes from swax, not from the model. If no tests were run, it says so. [More about how swax checks its work](docs/how-swax-checks-its-work.md)

## What it can do

<table>
<tr>
<td width="50%" valign="top">

### You see it before it happens

Each edit comes as a diff and each command in full. You decide how much swax may do alone, from *read only* to *full access*.

[Safety and permissions →](docs/safety.md)

</td>
<td width="50%"><img src="docs/images/ask-before-edit.png" alt="swax shows a change and asks: Allow, Allow for this chat, or Deny"></td>
</tr>
<tr>
<td valign="top">

### It asks when it is not sure

If your wish can mean two things, you get a question with answers to click, or you write your own.

[How swax checks its work →](docs/how-swax-checks-its-work.md)

</td>
<td><img src="docs/images/question.png" alt="A question with three answers to choose from"></td>
</tr>
<tr>
<td valign="top">

### Your personal data can stay with you

Press the eye in VS Code. The model then gets placeholders instead of names, e-mail addresses and numbers. You still see the real ones, and can compare both sides.

[What it hides, and what it can't →](vscode/README.md#hide-personal-data-from-the-model)

</td>
<td><img src="docs/images/masking.png" alt="Left the real data on your computer, right the placeholders that the model has"></td>
</tr>
<tr>
<td valign="top">

### Any model, also your own

OpenRouter, OpenAI, Anthropic, Google, Groq, Mistral, DeepSeek and more. Or Ollama, LM Studio, vLLM and llama.cpp on your computer, found by themselves.

[Models and keys →](docs/models.md)

</td>
<td><img src="docs/images/models-local.png" alt="The list of local models, with their size and whether they can use tools"></td>
</tr>
<tr>
<td valign="top">

### You see where the tokens go

One click shows what fills the memory of the model, how much is free, and what the chat has cost so far, where the price is known. `/budget` sets a hard limit.

[Chats, memory and costs →](docs/sessions-and-memory.md)

</td>
<td><img src="docs/images/context.png" alt="The context view: messages, tools, system prompt and free space, each with its percentage"></td>
</tr>
</table>

**And there is more:**

| | |
|---|---|
| **[Helpers and teams](docs/agents-and-teams.md)** | Several agents at once, each in its own copy of the project, merged when you agree |
| **[Skills, MCP and hooks](docs/skills-mcp-hooks.md)** | 82 skills come with swax, and it finds those of Claude Code and Codex |
| **[Web pages and apps](docs/how-swax-checks-its-work.md#it-tries-what-it-built)** | It opens your page in a hidden browser, clicks through it, and reports what is broken |
| **[Search by meaning](docs/sessions-and-memory.md#search-by-meaning)** | Find code, chats, pictures and recordings by what they are about, on your own computer |
| **[Work with friends](docs/network.md)** | Encrypted chat between two swax, questions to each other's agents, from any network |
| **[Scripts and CI](docs/automation.md)** | `swax -p` for one question, JSON for programs, a web page to watch it work |
| **[Measure it](docs/evals.md)** | Test suites with hard tasks, to compare models or find a step back |

## In the terminal

The same agent, the same commands, the same chats.

<p align="center"><img src="docs/images/terminal.png" alt="swax in the terminal repairs two mistakes and runs the tests" width="820"></p>

```bash
swax                                       # start in this folder
swax -c                                    # go on with the last chat
swax -p "explain this project"             # one question, only the answer
git diff | swax -p "review this diff"      # give it something to read
swax --permissions plan                    # it may read and plan, and change nothing
```

## In VS Code

<p align="center"><img src="docs/images/vscode-start.png" alt="The start screen of swax next to your code" width="820"></p>

The extension is not in the Marketplace yet, so you build it once. It has no dependencies:

```bash
git clone https://github.com/OTE22/swax.git
cd swax/vscode
node build.js                              # makes swax-<version>.vsix
code --install-extension swax-<version>.vsix
```

Then open a folder and press `Alt+Shift+S`. [Everything the extension can do →](vscode/README.md)

## The commands you need most

Type `/` to see all of them. `/<command> --describe` explains any of them, also while swax works.

| You want to | Type |
|---|---|
| Choose a model, or connect a provider | `/list`, `/provider connect` |
| Have a plan first, without any change | `/plan <goal>` |
| Say something while it works | `/btw` adds a note, `/steer` changes direction, `/stop` stops |
| See or take back changes | `/diff`, `/changes`, `/rewind` |
| Have your changes reviewed | `/review` |
| Go on with an earlier chat, or branch it | `/resume`, `/fork` |
| Teach it a rule for this project | `/init`, `/memory add <rule>` |
| Do a second job next to this one | `/bg <task>`, `/swarm` |
| Limit what it may spend | `/budget daily 5.00` |
| Find out why something does not work | `/doctor`, `/status` |

[The whole list, with examples →](docs/commands.md)

## How much may it do alone?

| Mode | It does by itself | It asks |
|---|---|---|
| **Ask first** `default` | reads | before every edit and command |
| **Auto-edit** `auto-edit` | reads and edits | before commands |
| **Plan** `plan` | reads and plans | never, because it changes nothing |
| **Full access** `yolo` | everything | almost never. Only for a folder that you can afford to lose |

Switch with `/permissions <mode>`, or in VS Code with `Shift+Tab`. A folder from somebody else can bring its own hooks and rules; swax uses them only after you say yes. [Sandboxes, guardrails and limits →](docs/safety.md)

## When something does not work

| You see | Do this |
|---|---|
| The model does not answer | `/provider test`, then `/list` and choose another one |
| "Too many requests" | Free models have limits. swax waits and goes on, or you choose another one |
| A local model talks, but changes nothing | It has no tools. `/list local` shows which ones do |
| It goes in circles | `/stop`, then say what you see and what you expect |
| It says it is finished, but it is not | Tell it what you did and saw, and add a picture with `@picture.png` |
| Anything else | `/doctor` |

Still stuck? [Open an issue](https://github.com/OTE22/swax/issues) with what `/doctor` says. Look over it first: it shows folder names of your computer.

## Good to know

- Your messages, and the code swax reads for them, go to the provider of the model you chose. With a local model they stay on your computer.
- A small local model can handle small tasks. For a whole app, take a strong one.
- Like every agent, swax can be wrong. Read the changes before you ship them.
- **About the pictures:** they show the real swax in a small demo project with invented people. Edits, commands and test results are real. The answers of the model were written beforehand, so that the pictures can be made again.

## Take part

```bash
git clone https://github.com/OTE22/swax.git && cd swax
uv sync
uv run pytest                              # more than 5,200 tests, no key and no network needed
```

[Development guide](docs/development.md): how the code is laid out, tests, releases. swax is built on [Pydantic AI](https://ai.pydantic.dev).

## License

swax is free under the [MIT License](LICENSE). You may use, change, share and sell it, also at work. **One condition:** keep the copyright line and the license text in every copy, or larger part, of swax that you pass on. It comes without a warranty.

If you build on swax, a link is welcome: `Based on swax by OTE22, https://github.com/OTE22/swax, MIT License`.

The skills that come with swax were written by others, [under MIT and Apache 2.0](swarm/bundled_skills/THIRD_PARTY.md).
