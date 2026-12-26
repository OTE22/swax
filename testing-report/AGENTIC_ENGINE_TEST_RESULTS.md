# The agent's own loop

One whole session with a real model, and a model server that misbehaves on purpose (`scripts/chaos.py`). Checked every time: swax ends, says what is wrong, gives a right exit code, writes no file from half a tool call, and never calls half an answer a whole one.

The same call for ever and changing calls for ever both end at the step limit.

<!-- table -->

| ID | Test | Status | Seconds | Seen |
|---|---|---|---|---|
| WOR-001 | nemotron-3.5-super-vl:free: make the project guide | PASS | 1.9 |  |
| WOR-002 | nemotron-3.5-super-vl:free: which model is it | PASS | 1.9 |  |
| WOR-003 | nemotron-3.5-super-vl:free: understand the project | PASS | 4.9 |  |
| WOR-004 | nemotron-3.5-super-vl:free: change the code | PASS | 11.7 |  |
| WOR-005 | nemotron-3.5-super-vl:free: review the change | PASS | 1.9 |  |
| WOR-006 | nemotron-3.5-super-vl:free: the tests that it wrote pass | PASS | 9.7 |  |
| WOR-007 | nemotron-3.5-super-vl:free: the checkpoints | PASS | 1.9 |  |
| WOR-008 | nemotron-3.5-super-vl:free: undo the change | PASS | 1.9 |  |
| WOR-009 | nemotron-3.5-super-vl:free: a new chat remembers nothing | PASS | 1.9 |  |
| WOR-010 | nemotron-3.5-super-vl:free: and works | PASS | 1.9 |  |
| WOR-011 | nemotron-3.5-super-vl:free: exit | PASS |  |  |
| WOR-012 | nemotron-3.5-super-vl:free: go on with -c from outside | PASS |  | FRESH |
| WOR-013 | nemotron-3.5-super-vl:free: the key is in no file and not on the screen | PASS |  | [] |
| FAI-001 | good | PASS | 14.3 | exit 0, 1 requests, |
| FAI-002 | 429_then_good | PASS | 15.8 | exit 0, 2 requests, |
| FAI-003 | 429_always | PASS | 157.9 | exit 1, 24 requests, ModelRateLimitError: status_code: 429, model_name: m, body: {'message': 'slow down', 'code': 1} |
| FAI-004 | 429_quota | PASS | 16.0 | exit 1, 3 requests, ModelQuotaExceededError: status_code: 429, model_name: m, body: {'message': 'You exceeded your current quota', 'code': 'insufficie |
| FAI-005 | 500_then_good | PASS | 14.9 | exit 0, 2 requests, |
| FAI-006 | 500_always | PASS | 16.8 | exit 1, 3 requests, ModelServerError: status_code: 500, model_name: m, body: {'message': 'oops', 'code': 1} |
| FAI-007 | 401 | PASS | 15.1 | exit 1, 1 requests, ModelAuthenticationError: status_code: 401, model_name: m, body: {'message': 'bad key [key]', 'code': 1} |
| FAI-008 | 402 | PASS | 14.6 | exit 1, 1 requests, ModelQuotaExceededError: status_code: 402, model_name: m, body: {'message': 'Insufficient credits', 'code': 1} |
| FAI-009 | html_200 | PASS | 14.5 | exit 1, 1 requests, ModelEmptyResponseError: Streamed response ended without content or tool calls |
| FAI-010 | garbage_stream | PASS | 15.2 | exit 1, 1 requests, ModelAPIError: Failed to decode response as JSON: Expecting property name enclosed in double quotes: line 1 column 2 (char 1) |
| FAI-011 | empty | PASS | 15.6 | exit 1, 4 requests, OutputRetriesExceeded: Exceeded maximum output retries (3) |
| FAI-012 | no_body | PASS | 14.8 | exit 1, 1 requests, ModelEmptyResponseError: Streamed response ended without content or tool calls |
| FAI-013 | cut_text | PASS | 15.0 | exit 1, 1 requests, ModelConnectionError: Connection error. |
| FAI-014 | cut_tool | PASS | 16.1 | exit 1, 1 requests, ModelConnectionError: Connection error. |
| FAI-015 | hang_up | PASS | 20.9 | exit 1, 6 requests, ModelConnectionError: Connection error. |
| FAI-016 | length | PASS | 15.8 | exit 1, 1 requests, The answer is not complete: it reached the most that this model writes at once. Ask for a shorter answer, or go on with `swax -c - |
| FAI-017 | long | PASS | 18.0 | exit 0, 1 requests, |
| FAI-018 | bad_args | PASS | 11.8 | exit 0, 2 requests, |
| FAI-019 | unknown_tool | PASS | 11.8 | exit 0, 2 requests, |
| FAI-020 | bad_type | PASS | 12.0 | exit 0, 2 requests, |
| FAI-021 | same_call_forever | PASS | 12.9 | exit 1, 12 requests, stopped after 12 steps, before the task was finished. Go on with `swax -c -p "continue"`, or allow more with --max-steps N. |
| FAI-022 | other_calls_forever | PASS | 12.4 | exit 1, 12 requests, stopped after 12 steps, before the task was finished. Go on with `swax -c -p "continue"`, or allow more with --max-steps N. |
| FAI-023 | error_in_stream | PASS | 11.6 | exit 1, 1 requests, ModelServerError: status_code: 502, model_name: m, body: {'message': 'Provider disconnected', 'code': 502} |
| FAI-024 | bad_unicode | PASS | 11.1 | exit 0, 1 requests, |
| FAI-025 | refused | PASS | 26.8 | exit 1, 0 requests, ModelConnectionError: Connection error. |
| FAI-026 | a normal start | PASS |  |  |
| FAI-027 | all settings files hold '' | PASS |  | swax: its MCP servers are left out: C:/Users/<user>\AppData\Local\Temp\rec-home-mx0tmy1i\mcp.json can't be read: Expecting value: line 1 column 1 (cha |
| FAI-028 | all settings files hold '{' | PASS |  | swax: its MCP servers are left out: C:/Users/<user>\AppData\Local\Temp\rec-home-mx0tmy1i\mcp.json can't be read: Expecting property name enclosed in d |
| FAI-029 | all settings files hold '[]' | PASS |  | swax: its MCP servers are left out: C:/Users/<user>\AppData\Local\Temp\rec-home-mx0tmy1i\mcp.json must look like {"mcpServers": {...}} |
| FAI-030 | all settings files hold 'null' | PASS |  | swax: its MCP servers are left out: C:/Users/<user>\AppData\Local\Temp\rec-home-mx0tmy1i\mcp.json must look like {"mcpServers": {...}} |
| FAI-031 | all settings files hold '\x00\x01\x02' | PASS |  | swax: its MCP servers are left out: C:/Users/<user>\AppData\Local\Temp\rec-home-mx0tmy1i\mcp.json can't be read: Expecting value: line 1 column 1 (cha |
| FAI-032 | all settings files hold '{"recent_mod' | PASS |  |  |
| FAI-033 | the newest saved chat is cut in half: -c still works | PASS |  |  |
| FAI-034 | killed in the middle of an answer, then started again | PASS |  |  |
| FAI-035 | a read-only file: the model is told, the file is whole | PASS |  | ["Error: PermissionError: [Errno 13] Permission denied: 'C:/Users/<user>\\\\AppData\\\\Local\\\\Temp\\\\rec-13k8yhl0\\\\ro.txt'"] |
| FAI-036 | the swax home can't be made: no traceback | PASS |  |  |
