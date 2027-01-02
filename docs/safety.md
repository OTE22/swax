# Safety and permissions

[← All guides](README.md)

| You want | Use |
|---|---|
| to decide what swax may do without asking | [Modes and rules](#modes-and-rules) |
| to keep commands away from the rest of your computer | [Sandboxes](#sandboxes) |
| to open a folder from somebody else | [Folders from other people](#folders-from-other-people) |
| to let it use your mail, Excel or browser | [Your apps](#your-apps) |
| to know what is checked all the time | [Guardrails](#guardrails) |
| to hide names and numbers from the model | [Personal data](../vscode/README.md#hide-personal-data-from-the-model) |

## Modes and rules

<p><img src="images/ask-before-edit.png" alt="swax shows the change and asks" width="620"></p>

| Mode | It does by itself | It asks |
|---|---|---|
| `default` | reads | before every edit and command |
| `auto-edit` | reads and edits | before commands |
| `plan` | reads and plans | never, because it changes nothing |
| `yolo` (full access) | everything | see below |

Choose with `swax --permissions auto-edit`, `/permissions auto-edit`, or `Shift+Tab` in VS Code.

**Full access still asks** when one of your own rules says so, before a command deletes the git history (`.git`, or the whole project with it), and, in VS Code, before it sends, deletes or pays in an app.

**Answering in the terminal:** `y` once, `a` until swax closes, `s` always in this project, `n` no. The question stands above the input line; no window opens. In a `/chat` with a friend, put a `/` in front.

**Rules that stay:**

```text
/perm allow bash:pytest*
/perm deny bash:rm*
```

They are kept in `~/.swax/permissions.json` for every folder, and in `.agent/permissions.json` for one project. Both count.

## Sandboxes

A sandbox decides what a command can reach. Choose with `swax --sandbox <name>` or `/sandbox <name>`; `/sandbox` alone shows what is there.

| Name | What it is |
|---|---|
| `auto` | The normal setting. Takes the first that fits, see below |
| `docker` | A container that sees only this project. `/docker start` starts Docker first; swax never starts it without asking |
| `gvisor`, `microvm` | Stronger walls: gVisor, or a small virtual machine (Kata, Lima, Multipass, Firecracker, Cloud Hypervisor, WSL2) |
| `mxc` | Windows 11, without Docker or administrator rights. See below |
| `seatbelt` | macOS |
| `bubblewrap` | Linux |
| `os` | What your system offers |
| `workspace` | No wall, but each command starts in the project folder |
| `off` | None |

**`auto` takes, in this order:** `gvisor` or `microvm` if you set one up; `docker` if you chose an image (`SWAX_DOCKER_IMAGE`, or `/sandbox image <name>`); then that of your system: `seatbelt` on macOS, `bubblewrap`, `firejail` or `unshare` on Linux, `win-job` on Windows; then `workspace`.

**Network and keys.** Variables that look like secrets (`API_KEY`, `SECRET`, `TOKEN`, `PASSWORD`, `PRIVATE_KEY` and so on) are taken out of every command. The network is off where the sandbox can do that: containers, `bubblewrap`, `firejail`, `unshare`, `seatbelt`, `mxc`. **Not** with `win-job` or `workspace`. `/sandbox net on` and `off` switch it. A server in a container with the network on can be reached at `127.0.0.1`, on the ports its command names, only from this computer.

<details>
<summary><b>More about mxc on Windows 11</b></summary>

<br>

Windows keeps commands and tests inside the project. They can change only the project, and read only it and your programs. `/sandbox mxc` downloads it from Microsoft once (43 MB; its checksum is fixed in swax).

- A command that needs the network or your git sign-in is asked about. With full access it runs, and swax says so.
- `/sandbox folder <path> [write]` allows one more folder.
- **Limits:** Git Bash can't start in it, `.git/hooks` and `.git/config` can't be changed, and Microsoft gets basic diagnostics that can't be turned off.

</details>

<details>
<summary><b>Your own programs and virtual machines</b></summary>

<br>

- swax looks for sandbox programs in the project (`.agent/bin`, `bin`, `tools`, and the folder itself), in `~/.swax/bin`, and in `PATH`. Those of a project count only after you trust it.
- Your own machine: `SWAX_MICROVM_CMD="my-vm --share {root} -- sh -c {cmd}"`. `{cmd}` is the whole command as one argument, so a shell inside must read it.

</details>

## Folders from other people

A project can bring its own hooks, MCP servers, permission rules, guardrails, sandbox programs, server addresses in `.env`, and git settings that start a program (`core.fsmonitor`, a filter, a diff tool).

**swax uses them only after you say yes, and asks again when they change.** Without a yes it works as usual, only without them (and without git, if it is the git settings). Rules that forbid something always count. `swax --trust` says yes for one run, `SWAX_TRUST=1` does it for CI.

## Your apps

`/apps` decides which programs, web addresses and MCP servers swax may use for mail, tables, documents, chat and so on.

- **`/apps wizard`** looks for the ones you use: the standard programs of your system, work apps that are open, and your MCP servers. This happens on your computer, nothing is uploaded, and nothing is allowed until you choose it.
- **Only what is on the list.** With the first app you add, swax stops guessing. Windows of all other apps are hidden from it, also with full access.
- **For each app** you set reading, writing, and sending or deleting. Sending, deleting, paying and signing in can only be *ask* or *block*.
- **Always off limits:** terminals, code editors, password programs, and the security windows of the system.
- `/apps check <app or address>` shows what would be allowed. In VS Code, click the shield.
- Your choices are in `~/.swax/apps.json`, never in a project.

## Guardrails

They check what comes in and what goes out, whatever the mode. Choose `relaxed`, `standard` (normal), `strict` or `off` with `/guardrails <name>`.

| Layer | What it does |
|---|---|
| 1. Hidden instructions | Finds orders to the model in web pages, tool results and files, and marks that text as not to be trusted |
| 2. Secrets | Takes out keys, private keys, tokens and cloud passwords, in both directions |
| 3. Addresses | Blocks internal cloud addresses such as `169.254.169.254`, also behind a name or a redirect |
| 4. Leaks | In `strict`, blocks sending data out after text that can't be trusted was read |
| 5. Loops | Stops endless repetition and runaway token use |
| 6. Record | Writes each decision to `~/.swax/guardrails_audit.jsonl` |

For layer 3, `~/.swax/guardrails.json` takes `allow_domains`, `deny_domains` and `ssrf_block_private_ips` (for localhost and private networks, normally off). They also count for every redirect.

Look and try: `/guardrails`, `/guardrails audit`, `/guardrails test <text>`, `/guardrails clear-taint`.

**These checks lower the risk. They do not remove it.** A new trick can get past a filter, so for a project you don't trust, use a sandbox too.
