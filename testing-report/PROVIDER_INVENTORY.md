# Providers

From `swarm/auth.py`. Models are found by asking the provider's own list (`swarm/catalog.py`), kept for a day.

| Provider | Id | Key | Address can be set with |
|---|---|---|---|
| OpenRouter | `openrouter` | `OPENROUTER_API_KEY` |  |
| OpenAI | `openai` | `OPENAI_API_KEY` | `OPENAI_BASE_URL` |
| Anthropic | `anthropic` | `ANTHROPIC_API_KEY` |  |
| Google Gemini | `google` | `GEMINI_API_KEY` |  |
| Groq | `groq` | `GROQ_API_KEY` |  |
| Ollama (Local) | `ollama` | none needed | `OLLAMA_BASE_URL` |
| Custom OpenAI-Compatible | `compat` | `API_KEY` | `BASE_URL` |
| Mistral AI | `mistral` | `MISTRAL_API_KEY` |  |
| DeepSeek | `deepseek` | `DEEPSEEK_API_KEY` |  |
| Z.ai | `zai` | `ZAI_API_KEY` |  |
| OpenCode Zen | `opencode` | `OPENCODE_API_KEY` |  |
| OpenCode Go | `opencode-go` | `OPENCODE_GO_API_KEY` |  |
| NVIDIA NIM | `nvidia` | `NVIDIA_API_KEY` |  |
| Cerebras | `cerebras` | `CEREBRAS_API_KEY` |  |
| Together AI | `together` | `TOGETHER_API_KEY` |  |
| Fireworks AI | `fireworks` | `FIREWORKS_API_KEY` |  |
| SiliconFlow | `siliconflow` | `SILICONFLOW_API_KEY` |  |
| LM Studio (Local) | `lmstudio` | none needed | `LMSTUDIO_BASE_URL` |
| vLLM (Local) | `vllm` | none needed | `VLLM_BASE_URL` |
