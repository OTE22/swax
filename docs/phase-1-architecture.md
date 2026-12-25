# Swax: Phase 1 audit and proposed architecture

25 December 2026. **Approved on 25 December 2026**, with the decisions in section 12. The audit describes Swax before the work began.

"Checked" means it was read in the code or tried on this Windows PC (Python 3.14). "Source" means it comes from the project's own documentation. Everything else is a proposal.

## Summary

1. **About half of the request already exists.** Swax has a model picker with Free and Paid tabs, OpenRouter and Ollama discovery, key setup, signed friend identities, sealed messages, a relay with a 24-hour inbox, and approval of every remote answer. The plan extends these parts.
2. **Three offered providers don't work today.** Anthropic, Google Gemini and Groq are in the list, but a normal installation can't load them (section 1.4). This should be fixed first.
3. **iroh is suitable.** The official Python package 2.0.0 ran on this PC. Swax's existing identity key gave the same public key in iroh, so current friends can be kept. No Rust service is needed. Two different networks have not been tried yet.
4. **Provider keys are stored as plain text today.** They should move to Windows Credential Manager.
5. **The decisions** are in section 12.

## 1. The existing architecture

### 1.1 What Swax is

Swax is not a classic desktop app. It is one Python program (about 33,000 lines, `swarm/`) with several ways in, and it has no separate server.

```
 Terminal chat      VS Code extension       Headless / JSON       Local web page
 cli/app.py         vscode/ (JavaScript)    cli/headless.py       cli/web.py
     |                   |  JSON over stdin/stdout |                   |
     |                   +--> cli/acp.py           |                   |
     +-------------------------+--+----------------+-------------------+
                               v
                    Hub (hub.py): several sessions on one loop
                               |
                    Harness (harness.py): one agent = model + tools + context
              +----------------+------------------+--------------------+
              v                v                  v                    v
        providers.py      tools/ + MCP      context/, sessions    security/
        auth.py           sandboxed shell   memory, checkpoints   permissions, guardrails,
        catalog.py                                                masking, sandbox
        resilience.py

     net/node.py  --WebSocket-->  net/relay.py  <--WebSocket--  a friend's net/node.py
     (identity, friends, approvals)   (routing, 24 h inbox)
```

The AI part is built on Pydantic AI 2.83.

### 1.2 What exists and what is missing

| Area | Exists | Missing |
|---|---|---|
| Slash commands | 54 commands, aliases, help for each, clear error for unknown ones | Descriptions while typing, argument completion, one list shared with the extension |
| Providers | 7 entries, key setup, OpenAI-compatible servers | Connection test, statuses, usage, OAuth, more providers, two custom servers at once |
| Models | Live OpenRouter list (24 h cache), installed Ollama models, a fixed list for the others | Discovery for the others, limits and abilities, "unknown price", "subscription" |
| Agents | Several at once, own model each, sandboxed ones for friends | Saved agent definitions (name, instructions, model, tools) |
| Friends | Signed identity, requests, blocking, trust | One-time invitations, QR code, last seen |
| Network | Relay, reconnecting, sealed messages, 24 h inbox | Direct connections, zero setup, local queue with delivery status |
| Agent to agent | Questions with approval, council, checked answers | A2A format, progress, artifacts, cancelling by the asker |
| Security | Permission modes, sandbox, SSRF guard, audit log, rate limits | Protected key storage |
| Tests | 767 passed, 6 skipped (Python), 34 passed (extension) | Tests with real accounts and two networks |

### 1.3 Where data is stored

There is no central database. `~/.swax/` holds JSON files: `auth.json` (keys), `config.json`, `identity.json`, `friends.json`, `net.json`, saved chats and audit logs. SQLite is used only by the new search by meaning.

### 1.4 Problems found

| # | Problem | Effect | Where |
|---|---|---|---|
| 1 | Anthropic, Gemini and Groq fail to load. Two need packages that are not installed, and the name `google-gla` no longer exists in Pydantic AI | The user picks one, enters a key, and gets an error | `swarm/auth.py`, `swarm/providers.py` |
| 2 | API keys are plain text in `auth.json`, and the private identity key in `identity.json` | Any program running as the user can read them | `swarm/auth.py`, `swarm/net/identity.py` |
| 3 | Keys are put into environment variables. The shell sandbox removes them, but **every MCP server the user adds receives them all** | A bad MCP server could steal provider keys | `swarm/tools/mcp_client.py:143` |
| 4 | "Connected" only means that a key is present | A wrong key looks connected | `swarm/auth.py` |
| 5 | A model without a known price is counted as $0.00 | Paid use can look free | `swarm/costs.py` |
| 6 | Prices and most model lists are fixed in the code, and "free tier" is shown as "free" | They become outdated and can be wrong | `swarm/auth.py`, `swarm/costs.py` |
| 7 | Only one custom OpenAI-compatible server is possible | vLLM and LM Studio can't be used side by side | `swarm/providers.py` |
| 8 | The terminal and the extension keep separate command lists | A new command must be added twice | `swarm/cli/app.py`, `vscode/media/app.js` |

## 2. Provider management

### 2.1 Structure

```
swarm/ai/
  registry.py      provider id -> adapter; a duplicate id is an error
  base.py          the common interface
  openai_like.py   one adapter for all OpenAI-compatible services
  anthropic.py  gemini.py  openrouter.py  opencode.py  zai.py  nvidia.py  local.py
  catalog.py       models in one form, with price and origin
  vault.py         keys
```

`providers.make_model()` stays the only door for the rest of Swax, so chats, helpers and tests keep working.

Pydantic AI already generates, streams and calls tools, so adapters don't repeat that. An adapter supplies what is missing: how to sign in, test, list models, read prices and usage, and which protocol to use.

### 2.2 Providers

| Provider | Loads today | Model list without key | Notes |
|---|---|---|---|
| OpenRouter | yes | yes, 490 models | Names, prices, limits and abilities included. 18 are free, 9 have variable prices |
| OpenCode Zen | no | yes, 145 | Pay per use. Names, prices, limits and the right protocol per model included |
| OpenCode Go | no | yes, 42 | Subscription. Prices can depend on the time of day |
| NVIDIA NIM | no (only as custom server) | yes, 33 | IDs only: no names, prices or abilities |
| Z.ai | yes | no | Pay-as-you-go and the Coding Plan have different addresses |
| DeepSeek, Cerebras, Together, Fireworks | yes | no (Fireworks not tried) | Already in Pydantic AI |
| Anthropic, Groq, Mistral | no, package missing | Groq: no; others not tried | To be fixed |
| Google Gemini | no, name outdated | not tried | To be fixed |
| OpenAI | yes | not tried | Chat Completions today; Responses API to be added |
| Ollama, vLLM, LM Studio | Ollama yes, others as custom server | local | Several servers, each with a name |
| SiliconFlow | no | not tried | OpenAI-compatible adapter; address and limits to be verified |

**Z.ai Coding Plan:** its rules limit the subscription to officially supported tools, and other use may restrict the account. I propose supporting the pay-as-you-go API and leaving the plan out until Z.ai lists Swax or confirms it.

### 2.3 What "connected" means

| Status | Shown when |
|---|---|
| Connected | A request that needs the key has worked. The time of the test is shown |
| Not tested | A key is saved but has not been tested, for example when offline |
| Authentication failed | The provider refused the key |
| Connection failed | No answer, wrong address or certificate problem |
| Rate limited | Too many requests, with the reset time if known |
| Credits or subscription exhausted | The provider says so |
| Disabled / Not configured | Turned off by the user / no key |

A model list is not always a proof: OpenRouter, OpenCode and NVIDIA give it to anybody. The test therefore uses an account request where one exists. Otherwise it sends a one-word request to a model, after telling the user that this may cost a very small amount.

## 3. Slash commands

One registry describes each command: name, aliases, description, arguments, when it may run, and where (terminal, extension or both). The terminal and the extension read the same registry. A duplicate name stops the tests.

| Command | Result |
|---|---|
| `/provider`, `connect`, `list`, `status`, `test`, `refresh`, `disconnect`, `usage` | As specified. `disconnect` asks first |
| `/list [free / paid / local / <provider>]` | The existing picker with more details. Selecting a model switches to it |
| `/models` | Same as `/list` |
| `/model` | Only the full name and the provider, or `No model selected` |
| `/model <provider/id>`, `/model default` | Switches and confirms with the full name |
| `/connect`, `/login`, `/setup`, `/auth` | Keep working and open `/provider connect` |

**Changes for existing users:** `/model` opens the picker today, and `/models` is its alias. The picker moves to `/list`. `/model free`, `paid`, `connected` and `list` would keep working by opening the matching list. In the extension, clicking the model name still opens the picker.

Both `openrouter/vendor/model` and the present form `openrouter:vendor/model` are accepted. A bare `vendor/model` still means OpenRouter, as today, unless the first part is a known provider name. `openrouter/free` and `nvidia/...` are existing OpenRouter ids, so they need an exact rule: an id in the OpenRouter list wins, and the confirmation always names the provider.

## 4. Models, names and prices

Each model has: official name, id, provider, input and output price, class, context, maximum output, abilities, availability, origin of the data and time of the last refresh.

**Class**

| Class | Only when |
|---|---|
| Free | The provider's own data gives price 0 for this model |
| Paid | A price above 0 is known, or the price is variable |
| Subscription | It belongs to a plan such as OpenCode Go. Never shown as free |
| Local | It runs on the user's own server |
| Unknown price | Anything else. Never counted as $0.00 |

A "free tier", as at Groq or Gemini, depends on the account and its limits. These models are shown as "Unknown price" with the note "may have a free tier", unless the provider reports it.

**Official name:** taken from the provider. If it gives only an id, Swax looks for the exact same model in the OpenRouter or OpenCode lists. If nothing matches exactly, it shows `Name not published (id: ...)`. This is the only case where an id appears in `/model`: guessing a name would break your rule, and showing nothing would hide which model is active.

**Refresh:** lists stay in `~/.swax/cache/` for 24 hours. `/provider refresh` renews them. Offline, the old list is shown with its age.

**Fallback:** today Swax only replaces a free model by another free one, and never a paid one. This stays the default. Another order is used only if the user sets it, with a token limit. Every switch is shown.

## 5. Agents

A saved agent is a file in `~/.swax/agents/`: id, name, description, instructions, provider, model, fallback, tools, permission mode, memory and token limit. `/spawn <name>` starts it in the existing Hub, which already runs several agents with different models at once. The Hub does not depend on the terminal or the extension.

## 6. Peer-to-peer network

### 6.1 iroh: what was verified

| Question | Result |
|---|---|
| Official Python package | Checked: `iroh` 2.0.0, 21 December 2026, no further dependencies, 15.5 MB on disk |
| Windows and Python 3.14 | Checked: two endpoints on this PC connected in 8 ms and sent 1 MB in both directions, without a relay |
| Identity | Checked: a key made as Swax makes it gives the same public key as iroh id, and the other side sees it as proven |
| Platforms | Windows x64, Mac with Apple chip, Linux x64/ARM. **No package for Windows on ARM or Intel Macs**, so they keep today's relay |
| Licence | MIT or Apache 2.0 |
| Encryption | Source: QUIC with TLS 1.3 between both ends; a relay can't read the content |
| Direct connections | Source: roughly 9 of 10. Not measured by us |
| Public relays | Source: free, limited, **not meant for production** |

A Rust service is not needed. The package is young (version 2.0.0 is four days old), so the version is fixed and all iroh calls stay in one file.

### 6.2 Design

```
 Online switch
     |
 net/service.py       one background program per user; all Swax windows share it
     |
 net/transport.py     send(friend, message) / receive
     +-- iroh.py          1. direct path   2. iroh relay
     +-- today's relay    kept: 24 h inbox, old versions, other platforms
     |
 outbox (SQLite)      waits here until the friend confirms
```

- **Online** starts the service. **Offline** closes all connections and stops it.
- One shared service also solves a present limit: only one Swax window can be on the network at a time.
- Swax's own sealing and signatures stay inside the encrypted connection. One set of rules then holds for both transports, also if a relay is badly run.
- iroh's lookup service and relays can see which key connects, its IP address and when. They can't see names or content.
- The switch, the friend list and broadcast use the existing network page. No redesign.

### 6.3 Friends

An invitation holds the public keys, the address, a one-time secret and an expiry date, all signed. It can be a line of text or a QR code. The other side still approves. A used or expired invitation is refused.

Current friends stay: `friends.json` already stores the full public key, which is the iroh address.

Unknown callers reach only one thing: a rate-limited friend request. Everything else is refused before the content is read.

### 6.4 Without one central server

The goal is that no single server or owner is needed. A small helper stays necessary for a first contact and for strict routers, but it can be any of several.

| Stage | Content |
|---|---|
| 1 | Direct connections, remembered addresses of friends, search in the same Wi-Fi, a list of several relays that replace each other |
| 2, later | Friends tell each other where a common friend is, and pass on sealed data for each other. Off until the owner turns it on |

### 6.5 Who is online

A person fills in a card: name, profession and skills, in their own words. While they are online, Swax sends a signed heartbeat about every 30 seconds. After about 90 seconds without one they disappear.

- **Three choices:** Offline, Friends only (the default) and Everyone.
- The card holds only what the person typed. No email, project, file or place.
- A short code from the key stands next to each name, because names are not unique. The profession is shown as the person's own words, not as verified.
- **Connect** sends a request with a short message. Nothing else is possible before it is accepted. There is a daily limit, blocking and reporting.
- iroh has no such list. It lives on Swax relays, and Swax sends its heartbeat to more than one. At least one public server is needed.

### 6.6 Skills of other Swax programs

A Swax can ask another one that is better at something. The skills stand on the card, and Swax finds them by meaning.

| Who | May be asked |
|---|---|
| A friend marked as trusted | By Swax itself, within a daily limit set by the user |
| Any other friend | After the user agrees, each time |
| A stranger | Not at all. Only a friend request |

- The question passes the secret filter, and masking if it is on, also when Swax asks by itself. The user can see every question in the history.
- The other owner still approves each answer and sets a limit for helping.
- The answer is advice, never a command.
- Ratings come only from people who really asked, and friends count more than strangers.
- Order: cards, asking, ratings, and copying a skill last. A copied skill is shown to the user before it is installed.

## 7. A2A

Checked: `a2a-sdk` 1.4.1 (Apache 2.0) implements A2A 1.0. It has a public `ClientTransport` class and a `register` function, so an iroh transport can be added without changing the SDK. A2A allows such custom bindings if they are declared in the Agent Card.

| A2A | In Swax |
|---|---|
| Agent Card | Made from a saved agent, only the fields marked as shared. Shown to approved friends only |
| Send message, task | One iroh stream per task, then the **existing approval** by the user |
| Status and progress | Events of the Hub |
| Result, artifact | The answer is approved before it leaves. Files are quarantined, size-limited and never run |
| Cancel | Stops the session on the other PC |

A remote task runs in the sandboxed session that answers friends today: no shell, no writing, no keys, no computer control, and only project files the owner allowed.

The SDK brings 7 to 8 further packages, among them protobuf and a Google API library. It is loaded only when A2A is used, so Swax still starts quickly.

## 8. Offline messages

| | Waits on your PC (new) | Waits on a relay (as today) |
|---|---|---|
| Used | Always | Only with a Swax relay |
| Both must be online | Yes, at some moment | No |
| Kept | 7 days (proposal) | 24 hours, unchanged |
| Shown as | "Waits on this PC" | "Waits at the relay" |

Each message has an id. The receiver confirms after saving it and ignores repeated ids. Retries wait longer each time and start at once when the friend appears. States: waiting, at the relay, delivered, expired, refused.

## 9. Security and trust

### 9.1 Who is trusted with what

| Party | Trusted for | Not trusted for |
|---|---|---|
| The user | Everything, asked before risky steps | |
| An approved friend | Sending messages and requests | Files, shell, keys, running anything |
| A friend's agent or its text | Nothing: it is treated as data | Giving instructions to your agent |
| Relay and lookup service | Passing on sealed data | Content, identity |
| AI provider | What you send it | Your other keys |
| Unknown peer | One friend request | Everything else |

### 9.2 Main threats

| Threat | Protection |
|---|---|
| Stolen keys from disk | Credential Manager. A program running as the same user can still ask for them; this can't be fully prevented |
| Keys leaking to tools | Keys go directly to the adapter, not into the environment. MCP servers get only the variables named for them |
| Keys in logs or messages | Existing secret filter, plus tests that search logs and network data for a planted key |
| Hidden instructions from a friend's agent | Sandboxed session, quarantine and approval, as today |
| Repeated or changed messages | Ids, signatures and time limits |
| Flooding | Limits per friend and in total; unknown callers are cut off early |
| Malicious server address | The SSRF guard for custom addresses. Local addresses only for providers marked as local. Redirects are not followed with a key |
| Stolen invitation | Works once, expires, needs approval |

### 9.3 Keys

The `keyring` package (MIT) uses Windows Credential Manager, the Mac Keychain or the Linux Secret Service. Moving a key: save it, read it back, compare, and only then remove it from `auth.json`. If the PC has no such store, Swax does not save the key and explains how to use an environment variable. A key in the user's own `.env` file is read as today and stays plain text; Swax says so.

**Masking:** today, secrets are filtered from questions and notes to friends, but personal data is hidden only from the AI model. With the eye icon on, messages, questions, answers and broadcasts would be masked too.

## 10. Data changes

One new SQLite file, `~/.swax/swax.db`. Existing JSON files keep their form, so an older Swax still works, except that it can't see keys that were moved.

| Table | Content |
|---|---|
| `outbox`, `seen` | Waiting messages (sealed), ids already received |
| `peers` | Last seen, kind of connection |
| `tasks`, `artifacts` | State of remote tasks |
| `provider_status` | Last test result and time. No keys |

New files: `agents/*.json`, cached model lists per provider. A backup is made before the first change.

## 11. Order of work

Provider adapters need commands to be tested, so phases 2 and 3 run together. The network trial comes early, because its result can change the design. Steps 2a, 2b and 2c + 3 are built and tested without real accounts.

| Step | Content | Done when |
|---|---|---|
| 2a | Fix Anthropic, Gemini, Groq. Stop passing keys to MCP servers. Unknown price is not $0 | Problems 1, 3 and 5 have tests |
| 2b | Keys in the credential store | No key in any file, log or message in the tests |
| 2c + 3 | Registry, `/provider`, `/list`, `/model`, completion | Your 23 provider and command tests |
| C | Every terminal command in the extension: `_swax/commands` lists them, `_swax/command` runs one with the terminal's own code (`swarm/cli/acp_commands.py`, `vscode/src/commands.js`) | Each command, typed in a real window, does what the terminal does |
| V | Voice recorder and cache timer in the chat box | Speech becomes text in the box; the timer matches the provider's answer |
| 4 | iroh trial, separate from Swax | Works between two PCs on two networks, direct and by relay |
| 5 | Online switch, invitations, outbox, broadcast, several relays, cards and the online list | The 7 P2P tests |
| 6 | Saved agents, A2A, asking another Swax for its skill, ratings | The 7 A2A tests |
| 7 | Attacks, broken networks, installation, speed | Report with open points |

After each step: the changed files, the test results and what was not tested.

### Files to change

| Files | Change |
|---|---|
| `swarm/providers.py`, `auth.py`, `catalog.py`, `costs.py`, `resilience.py` | Use the registry, prices and key store |
| `swarm/cli/app.py`, `docs.py`, `gui.py`, `models_ui.py`, `acp.py` | Command registry and new commands |
| `swarm/tools/mcp_client.py` | Clean environment |
| `swarm/net/node.py`, `social.py`, `identity.py`, `prefs.py`, `cli/acp_net.py` | Transport, invitations, key store |
| `swarm/hub.py` | Saved agents |
| `vscode/media/app.js`, `net.js`, `src/extension.js` | Commands, provider status, Online switch, broadcast |
| New: `swarm/ai/`, `swarm/net/service.py`, `transport.py`, `iroh.py`, `outbox.py`, `swarm/a2a/` | |

### Dependencies

| Package | Version | Licence | Used for |
|---|---|---|---|
| `iroh` | 2.0.0 | MIT / Apache 2.0 | Connections. Only on supported platforms |
| `a2a-sdk` | 1.4.1 | Apache 2.0 | Agent to agent |
| `keyring` | 25.7.0 | MIT | Keys |
| `segno` | 1.6.6 | BSD | QR code |
| Pydantic AI extras: `anthropic`, `google`, `groq`, `mistral` | with 2.83 | To be checked in step 2a | Providers that fail today |

### Tests

- **Automatic:** all existing tests, a stand-in server for each provider with real error answers, wrong and cut-off data, and two services on one PC with dropped connections.
- **With real accounts:** each provider you give a key for. The others are reported as "not tested".
- **Two networks:** needs a second PC with Swax on another connection, for example a phone hotspot.

### Not promised

- Usage and limits, only where the provider offers them.
- OAuth, only where a provider officially allows it for other apps. None has been confirmed yet.
- A message can't reach an offline friend while your PC is off, unless a relay is used.

## 12. Decisions

| # | Decision |
|---|---|
| 1 | `/model` shows only the name and the provider. The picker moves to `/list` |
| 2 | Saved keys move from `auth.json` to the credential store of the operating system |
| 3 | iroh's public relays for the trial. An own or paid relay before a public release |
| 4 | Messages wait up to 7 days on the sender's PC. The 24 hours of the Swax relay stay |
| 5 | The Z.ai Coding Plan is left out until Z.ai allows it |
| 6 | Voice recorder and cache timer come after step 3 and before the network |
| 7 | The network is built without one central server, in two stages (6.4) |
| 8 | Swax may ask trusted friends by itself within a daily limit (6.6) |

Still open: new users are visible to friends only until they choose Everyone. This is the assumption used here.

## Sources

- iroh: [Python package](https://pypi.org/project/iroh/), [bindings](https://github.com/n0-computer/iroh-ffi), [questions and answers](https://docs.iroh.computer/about/faq), [public relays](https://docs.iroh.computer/iroh-services/relays/public), [relay limits](https://docs.iroh.computer/relays/rate-limiting)
- A2A: [Python SDK](https://github.com/a2aproject/a2a-python), [package](https://pypi.org/project/a2a-sdk/), [custom bindings](https://msampathkumar.github.io/A2A/topics/custom-protocol-bindings/) (a copy of the specification; to be compared with the official one)
- OpenCode: [Zen](https://opencode.ai/docs/zen.md), [Go](https://opencode.ai/docs/go.md)
- Z.ai: [usage policy](https://docs.z.ai/devpack/usage-policy), [Coding Plan questions](https://docs.z.ai/devpack/faq)
- Model lists read directly on 25 December 2026: OpenRouter, OpenCode Zen and Go, NVIDIA
