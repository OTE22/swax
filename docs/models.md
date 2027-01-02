# Models and keys

[← All guides](README.md)

- [Connect a provider](#connect-a-provider)
- [Choose a model](#choose-a-model)
- [Models on your own computer](#models-on-your-own-computer)
- [Names of models](#names-of-models)
- [Settings with environment variables](#settings-with-environment-variables)
- [Save money and time](#save-money-and-time)

## Connect a provider

```text
/provider connect
```

swax asks for the key in a hidden field, tests it, and lets you choose a model. `/connect`, `/login`, `/setup` and `/auth` do the same, and so does `swax --setup` in the shell. If you choose a model that has no key yet, swax asks for one first.

- **Where keys are kept:** in the key store of your computer (Windows Credential Manager, Mac Keychain, Linux Secret Service). Not in a file, and they are never shown. Keys that an older swax wrote into `~/.swax/auth.json` are moved there.
- **`/provider`** shows every provider and its status. It counts as connected only after a real test.
- **`/provider test`, `refresh`, `usage`, `disable`, `enable`, `disconnect`** do what they say.

**Providers:** OpenRouter, OpenAI, Anthropic, Google Gemini, Groq, Mistral, DeepSeek, Z.ai, OpenCode Zen and Go, NVIDIA NIM, Cerebras, Together, Fireworks, SiliconFlow, Ollama, LM Studio, vLLM, llama.cpp, Jan, KoboldCpp, GPT4All, and any other server that talks like OpenAI.

## Choose a model

<p><img src="images/models-local.png" alt="The list of models, here those on this computer" width="620"></p>

| Type | What you get |
|---|---|
| `/list` or `/models` | A list with search: the models of your providers, every OpenRouter model, and those on this computer. It shows class, price, context and abilities, as far as the provider tells them |
| `/list free`, `/list local`, `/list groq` | A part of it |
| `/model` | The full name of the model in use, and its provider |
| `/model openrouter/openai/gpt-4.1` | Switch directly. Also `/model local/qwen`, `/model ultra`, `/model default` |
| `/effort` | How hard it thinks, for models that offer the choice |

In the list, type to filter, move with `↑` `↓`, choose with `Enter`, leave with `Esc`. `Tab` switches between All, Free, Paid, Plan, Local and Connected. You can also type the id of a model that is not listed and press `Enter`.

Your choice becomes the default in `~/.swax/config.json`, so `swax` works in every folder without a `.env` file.

**A model does not answer?** Choose another one while swax waits. The new one takes over the running task at once.

## Models on your own computer

Start Ollama, LM Studio, vLLM, llama.cpp, Jan, KoboldCpp or GPT4All, then type `/list local`. swax finds what is running.

- **Look for "tools".** A model without tools can talk, but not read or change files. The list says so.
- **On another computer:** `/provider connect ollama` also takes the address of a server of yours.
- **Be realistic:** small models manage small tasks. They can invent file names, and may not test what they changed.

## Names of models

| Name | Provider | Its key, or address |
|---|---|---|
| `super-vl`, `ultra`, `nvidia/...` | OpenRouter | `API_KEY` or `OPENROUTER_API_KEY` |
| `openai:<model>` | OpenAI | `OPENAI_API_KEY` (`OPENAI_BASE_URL` if you need it) |
| `anthropic:`, `google:`, `groq:`, `mistral:`, `deepseek:`, `zai:`, `cerebras:`, `together:`, `fireworks:`, `siliconflow:`, `nvidia:` | The provider itself | For example `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `NVIDIA_API_KEY` |
| `opencode:<model>`, `opencode-go:<model>` | OpenCode Zen, OpenCode Go | `OPENCODE_API_KEY` |
| `ollama:<model>` | Ollama here, or on another computer | `OLLAMA_BASE_URL` (normally `http://localhost:11434`) |
| `lmstudio:<model>`, `vllm:<model>` | On this computer | `LMSTUDIO_BASE_URL`, `VLLM_BASE_URL` |
| `compat:<model>` | Any server that talks like OpenAI | `BASE_URL` and `API_KEY` |
| `test`, `test:<answer>` | A pretend model, without a network | None |

Start with one of them: `swax ultra`, or `swax --model ollama:qwen3:8b`. Without a choice swax takes `super-vl`.

## Settings with environment variables

swax looks in this order, and the first one wins:

1. real environment variables;
2. the `.env` of the project, the nearest one from your folder upwards;
3. `~/.swax/.env`, for every folder.

Keys from any of them win over saved keys.

| Variable | What it does |
|---|---|
| `FAST_MODEL=<name>` | Searches by helpers and `/compact` use this smaller model |
| `SWAX_AUTO_FAST=1` | The same, and swax picks the smaller model of the same family |
| `SWAX_SUBAGENT_MODEL=<name>` | The model for short-lived helpers only |
| `SWAX_PROMPT_CACHE=5m` or `1h` | Asks the provider to keep the prompt that long, where it offers the choice. Unset, swax asks for nothing. `/cost` counts the higher price of writing to a cache |
| `TAVILY_API_KEY`, `BRAVE_API_KEY`, `EXA_API_KEY` | Makes `web_search` reliable. See below |
| `INCLUDE_HOME_SKILLS=0` | Leaves out the skills of Claude Code, Codex and others |
| `SWAX_HOME=<folder>` | Another place for `~/.swax` |

**Web search.** Without a key swax uses DuckDuckGo, which often refuses programs. swax then says so, and in VS Code it asks "Search in your browser instead?". Tavily, Brave and Exa have free plans; put the key into `~/.swax/.env`.

## Save money and time

- **`/route auto`** starts simple tasks on a fast, cheap or free model, and moves up to your main model when something fails. `/route eco` saves more. `/route off` ends it.
- **`/budget`** stops before you spend more than you want. See [Costs](sessions-and-memory.md#costs).
- **`/cost`** shows what you spent, what the cache saved, and the prices.
- **`/borrow @friend 200k`** uses a friend's account for a while, with their approval. See [the Swax Network](network.md#borrow-tokens).
