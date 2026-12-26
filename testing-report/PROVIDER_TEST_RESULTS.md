# Providers

There is one key on this computer: OpenRouter. So only OpenRouter is verified with real answers.

- **Real answers:** OpenRouter only.
- **Address, refusal and message proved with a made-up key:** all 15 providers that need a key. This does not prove that a right key works.
- **BLOCKED:** real answers from the 14 other key-based providers and from the 4 local kinds of server. Set the provider's key (names in `swarm/auth.py`) or start the server, then run `scripts/real_openrouter.py run <provider>:<model> out.json`.
- **Model list of OpenRouter:** 490 models from the raw API, the same 490 in swax. The three wrongly called free are fixed (B-004).

<!-- table -->

| ID | Test | Status | Seconds | Seen |
|---|---|---|---|---|
| PRO-001 | OpenRouter: before connecting it says that a key is missing | PASS |  | swax: no API key configured for `nvidia/nemotron-3.5-super-vl:free`. Run `swax --setup` to choose a provider/model and paste your API key. |
| PRO-002 | OpenRouter: connect | PASS |  | not tested |
| PRO-003 | OpenRouter: the key is in no file | PASS |  |  |
| PRO-004 | OpenRouter: a new process uses the saved key | PASS | 12.3 | ONE |
| PRO-005 | OpenRouter: another model answers when another is chosen | PASS | 10.2 | TWO |
| PRO-006 | OpenRouter: the chosen default is still there after a restart | PASS |  | THREE |
| PRO-007 | OpenRouter: lists its models | PASS |  | 490 |
| PRO-008 | OpenRouter: disconnect | PASS |  | True |
| PRO-009 | OpenRouter: after disconnecting it can't be used | PASS |  | swax: no API key configured for `nvidia/nemotron-3.5-super-vl:free`. Run `swax --setup` to choose a provider/model and paste your API key. |
| PRO-010 | openrouter: a made-up key is refused and said | PASS | 7.1 | ModelAuthenticationError: status_code: 401, model_name: nvidia/nemotron-3.5-super-vl:free, body: {'message': 'Invalid API key: this is not an OpenRout |
| PRO-011 | openai: a made-up key is refused and said | PASS | 7.3 | ModelAuthenticationError: status_code: 401, model_name: gpt-4.1-mini, body: {'message': 'Incorrect API key provided: [key] You can find your API key a |
| PRO-012 | anthropic: a made-up key is refused and said | PASS | 14.3 | ModelAuthenticationError: status_code: 401, model_name: claude-haiku-4-5, body: {'type': 'error', 'error': {'type': 'authentication_error', 'message': |
| PRO-013 | google: a made-up key is refused and said | PASS | 5.8 | ModelAuthenticationError: status_code: 400, model_name: gemini-2.5-flash, body: {'error': {'code': 400, 'message': 'API key not valid. Please pass a v |
| PRO-014 | groq: a made-up key is refused and said | PASS | 5.1 | ModelAuthenticationError: status_code: 401, model_name: llama-3.3-70b-versatile, body: {'error': {'message': 'Invalid API Key', 'type': 'invalid_reque |
| PRO-015 | mistral: a made-up key is refused and said | PASS | 6.4 | ModelAuthenticationError: status_code: 401, model_name: mistral-small-latest, body: {"detail":"Invalid API Key"} swax -p: ModelAuthenticationError: st |
| PRO-016 | deepseek: a made-up key is refused and said | PASS | 8.4 | ModelAuthenticationError: status_code: 401, model_name: deepseek-chat, body: {'message': 'Authentication Fails, Your api key: ****cdef is invalid (req |
| PRO-017 | zai: a made-up key is refused and said | PASS | 8.9 | ModelAuthenticationError: status_code: 401, model_name: glm-4.6, body: {'code': '401', 'message': 'token expired or incorrect'}swax -p: ModelAuthentic |
| PRO-018 | opencode: a made-up key is refused and said | PASS | 6.0 | swax -p: ValueError: OpenCode Zen: authentication failed: HTTP 401 |
| PRO-019 | opencode-go: a made-up key is refused and said | PASS | 5.7 | swax -p: ValueError: OpenCode Go: authentication failed: HTTP 401 |
| PRO-020 | nvidia: a made-up key is refused and said | PASS | 8.1 | ModelAuthenticationError: status_code: 401, model_name: nvidia/nemotron-3.5-super-vl-120b-a12b, body: {'status': 401, 'title': 'Unauthorized', 'detail |
| PRO-021 | cerebras: a made-up key is refused and said | PASS | 8.3 | ModelAuthenticationError: status_code: 401, model_name: llama3.1-8b, body: {'message': 'Wrong API Key', 'type': 'invalid_request_error', 'param': 'api |
| PRO-022 | together: a made-up key is refused and said | PASS | 8.3 | ModelAuthenticationError: status_code: 401, model_name: meta-llama/Llama-3.3-70B-Instruct-Turbo, body: {'message': 'Invalid API key provided. You can  |
| PRO-023 | fireworks: a made-up key is refused and said | PASS | 7.9 | ModelAuthenticationError: status_code: 403, model_name: accounts/fireworks/models/llama-v3p3-70b-instruct, body: <!doctype html><meta charset="utf-8"> |
| PRO-024 | siliconflow: a made-up key is refused and said | PASS | 7.2 | ModelAuthenticationError: status_code: 401, model_name: Qwen/Qwen3-8B, body: {'code': 30014, 'data': None, 'message': 'Token is invalid.'}swax -p: Mod |
| PRO-025 | ollama (no server here): says so | PASS | 22.5 | swax: no answer from the model, going on in 2s swax -p: ModelConnectionError: Connection error. |
| PRO-026 | compat (no server here): says so | PASS | 2.5 | swax: no API key configured for `compat:some-model`. Run `swax --setup` to choose a provider/model and paste your API key. |
| PRO-027 | lmstudio (no server here): says so | PASS | 22.6 | swax: no answer from the model, going on in 2s swax -p: ModelConnectionError: Connection error. |
| PRO-028 | vllm (no server here): says so | PASS | 22.5 | swax: no answer from the model, going on in 2s swax -p: ModelConnectionError: Connection error. |
| PRO-029 | openai: a real answer | BLOCKED |  | No key on this computer. NOT VERIFIED |
| PRO-030 | anthropic: a real answer | BLOCKED |  | No key on this computer. NOT VERIFIED |
| PRO-031 | google: a real answer | BLOCKED |  | No key on this computer. NOT VERIFIED |
| PRO-032 | groq: a real answer | BLOCKED |  | No key on this computer. NOT VERIFIED |
| PRO-033 | mistral: a real answer | BLOCKED |  | No key on this computer. NOT VERIFIED |
| PRO-034 | deepseek: a real answer | BLOCKED |  | No key on this computer. NOT VERIFIED |
| PRO-035 | zai: a real answer | BLOCKED |  | No key on this computer. NOT VERIFIED |
| PRO-036 | opencode: a real answer | BLOCKED |  | No key on this computer. NOT VERIFIED |
| PRO-037 | opencode-go: a real answer | BLOCKED |  | No key on this computer. NOT VERIFIED |
| PRO-038 | nvidia: a real answer | BLOCKED |  | No key on this computer. NOT VERIFIED |
| PRO-039 | cerebras: a real answer | BLOCKED |  | No key on this computer. NOT VERIFIED |
| PRO-040 | together: a real answer | BLOCKED |  | No key on this computer. NOT VERIFIED |
| PRO-041 | fireworks: a real answer | BLOCKED |  | No key on this computer. NOT VERIFIED |
| PRO-042 | siliconflow: a real answer | BLOCKED |  | No key on this computer. NOT VERIFIED |
| PRO-043 | ollama: a real answer | BLOCKED |  | No server on this computer. NOT VERIFIED |
| PRO-044 | lmstudio: a real answer | BLOCKED |  | No server on this computer. NOT VERIFIED |
| PRO-045 | vllm: a real answer | BLOCKED |  | No server on this computer. NOT VERIFIED |
| PRO-046 | compat (llama.cpp and others): a real answer | BLOCKED |  | No server on this computer. NOT VERIFIED |
