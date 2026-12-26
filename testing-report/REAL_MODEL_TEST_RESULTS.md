# Real models

Free models only, no money was spent. Coding tasks are judged by running the resulting files, never by what the model says.

- `nemotron-3.5-super-vl:free`: everything passes, and a whole working session (guide, question, change, tests, undo, new chat).
- `nemotron-3.5-lightning:free`: all coding tasks pass. After a stopped answer it went on counting instead of answering: that is the model.
- `glm-5.3:free`: very slow at the provider. What did not finish in 170 s is BLOCKED.
- `gemma-4-31b-it:free`: the provider refused with "too many requests" (429). BLOCKED.
- `nemotron-3-ultra:free`, the default model of this user: 404 at the provider during the whole campaign. swax answers with `super-vl` and says so.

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
| REA-001 | glm-5.3:free: text | PASS | 131.0 | first token 130.77 s, tokens [6029, 24], tools 0. |
| REA-002 | glm-5.3:free: memory | BLOCKED | 170.0 | first token None s, tokens [None, None], tools 0. no complete answer in 170 s: the provider is very slow |
| REA-003 | glm-5.3:free: json | BLOCKED | 170.0 | first token None s, tokens [None, None], tools 0. no complete answer in 170 s: the provider is very slow |
| REA-004 | glm-5.3:free: cancel | PASS | 9.0 | first token None s, tokens [None, None], tools 0. |
| REA-005 | glm-5.3:free: after_cancel | PASS | 62.8 | first token 60.55 s, tokens [6095, 335], tools 0. |
| REA-006 | glm-5.3:free: task:create | PASS | 35.7 | first token 23.13 s, tokens [12310, 266], tools 1. |
| REA-007 | glm-5.3:free: task:fix_bug | BLOCKED | 170.0 | first token 4.49 s, tokens [None, None], tools 6. no complete answer in 170 s: the provider is very slow |
| REA-008 | glm-5.3:free: task:multi_file | BLOCKED | 170.1 | first token None s, tokens [None, None], tools 0. no complete answer in 170 s: the provider is very slow |
| REA-009 | glm-5.3:free: task:tests | BLOCKED | 170.1 | first token 131.71 s, tokens [None, None], tools 2. no complete answer in 170 s: the provider is very slow |
| REA-010 | glm-5.3:free: task:missing_file | BLOCKED | 170.0 | first token 149.16 s, tokens [None, None], tools 2. no complete answer in 170 s: the provider is very slow |
| REA-011 | gemma-4-31b-it:free: text | BLOCKED | 26.1 | first token None s, tokens [None, None], tools 0. error: {'exc': ModelRateLimitError("status_code: 429, model_name: google/gemma-4-31b-it:free, body:  |
| REA-012 | gemma-4-31b-it:free: memory | BLOCKED | 46.2 | first token None s, tokens [None, None], tools 0. error: {'exc': ModelRateLimitError("status_code: 429, model_name: google/gemma-4-31b-it:free, body:  |
| REA-013 | gemma-4-31b-it:free: json | BLOCKED | 120.0 | first token None s, tokens [None, None], tools 0. error: {'exc': ModelRateLimitError("status_code: 429, model_name: google/gemma-4-31b-it:free, body:  |
| REA-014 | gemma-4-31b-it:free: cancel | PASS | 9.0 | first token None s, tokens [None, None], tools 0. (stopped after 9 s, as asked) |
| REA-015 | gemma-4-31b-it:free: after_cancel | BLOCKED | 50.0 | first token None s, tokens [None, None], tools 0. error: {'exc': ModelRateLimitError("status_code: 429, model_name: google/gemma-4-31b-it:free, body:  |
| REA-016 | gemma-4-31b-it:free: task:create | BLOCKED | 74.7 | first token None s, tokens [None, None], tools 0. error: {'exc': ModelRateLimitError("status_code: 429, model_name: google/gemma-4-31b-it:free, body:  |
| REA-017 | gemma-4-31b-it:free: task:fix_bug | BLOCKED | 60.0 | first token None s, tokens [None, None], tools 0. error: {'exc': ModelRateLimitError("status_code: 429, model_name: google/gemma-4-31b-it:free, body:  |
| REA-018 | gemma-4-31b-it:free: task:multi_file | BLOCKED | 23.7 | first token None s, tokens [None, None], tools 0. error: {'exc': ModelRateLimitError("status_code: 429, model_name: google/gemma-4-31b-it:free, body:  |
| REA-019 | gemma-4-31b-it:free: task:tests | BLOCKED | 23.3 | first token None s, tokens [None, None], tools 0. error: {'exc': ModelRateLimitError("status_code: 429, model_name: google/gemma-4-31b-it:free, body:  |
| REA-020 | gemma-4-31b-it:free: task:missing_file | BLOCKED | 23.6 | first token None s, tokens [None, None], tools 0. error: {'exc': ModelRateLimitError("status_code: 429, model_name: google/gemma-4-31b-it:free, body:  |
| REA-021 | nemotron-3.5-lightning:free: text | PASS | 5.0 | first token 3.84 s, tokens [7427, 105], tools 0. |
| REA-022 | nemotron-3.5-lightning:free: memory | PASS | 1.3 | first token 0.64 s, tokens [7485, 56], tools 0. |
| REA-023 | nemotron-3.5-lightning:free: json | PASS | 1.8 | first token 0.6 s, tokens [7528, 149], tools 0. |
| REA-024 | nemotron-3.5-lightning:free: cancel | PASS | 9.0 | first token 0.58 s, tokens [None, None], tools 0. (stopped after 9 s, as asked) |
| REA-025 | nemotron-3.5-lightning:free: after_cancel | FAIL | 59.4 | first token 1.25 s, tokens [7583, 5636], tools 0. |
| REA-026 | nemotron-3.5-lightning:free: task:create | PASS | 6.6 | first token 1.03 s, tokens [15059, 512], tools 1. |
| REA-027 | nemotron-3.5-lightning:free: task:fix_bug | PASS | 63.3 | first token 0.76 s, tokens [55024, 877], tools 6. |
| REA-028 | nemotron-3.5-lightning:free: task:multi_file | PASS | 122.6 | first token 1.54 s, tokens [105580, 1966], tools 14. |
| REA-029 | nemotron-3.5-lightning:free: task:tests | PASS | 72.0 | first token 0.79 s, tokens [63416, 927], tools 7. |
| REA-030 | nemotron-3.5-lightning:free: task:missing_file | PASS | 2.5 | first token 0.83 s, tokens [14925, 111], tools 1. |
| REA-031 | nemotron-3.5-super-vl:free: text | PASS | 3.5 | first token 3.21 s, tokens [7383, 31], tools 0. |
| REA-032 | nemotron-3.5-super-vl:free: memory | PASS | 1.7 | first token 1.16 s, tokens [7441, 45], tools 0. |
| REA-033 | nemotron-3.5-super-vl:free: json | PASS | 2.3 | first token 0.75 s, tokens [7484, 172], tools 0. |
| REA-034 | nemotron-3.5-super-vl:free: cancel | PASS | 9.0 | first token 0.81 s, tokens [None, None], tools 0. (stopped after 9 s, as asked) |
| REA-035 | nemotron-3.5-super-vl:free: after_cancel | PASS | 1.2 | first token 0.99 s, tokens [7539, 18], tools 0. |
| REA-036 | nemotron-3.5-super-vl:free: task:create | PASS | 7.5 | first token 2.69 s, tokens [14962, 366], tools 1. |
| REA-037 | nemotron-3.5-super-vl:free: task:fix_bug | PASS | 69.0 | first token 1.66 s, tokens [38490, 480], tools 6. |
| REA-038 | nemotron-3.5-super-vl:free: task:multi_file | PASS | 14.9 | first token 1.99 s, tokens [38754, 548], tools 9. |
| REA-039 | nemotron-3.5-super-vl:free: task:tests | PASS | 60.0 | first token 40.45 s, tokens [38362, 704], tools 5. |
| REA-040 | nemotron-3.5-super-vl:free: task:missing_file | PASS | 3.5 | first token 1.51 s, tokens [14838, 147], tools 1. |
| REA-041 | nemotron-3-ultra-550b-a55b:free: any request | BLOCKED | 2.8 | first token None s, tokens [None, None], tools 0. 404 at the provider: the model is not offered right now |
| REA-042 | nemotron-3.5-super-vl:free: 1 requests at once | PASS | 5.0 | right 1, median first token 4.68 s, waits 0 |
| REA-043 | nemotron-3.5-super-vl:free: 2 requests at once | PASS | 1.7 | right 2, median first token 1.38 s, waits 0 |
| REA-044 | nemotron-3.5-super-vl:free: 5 requests at once | PASS | 3.9 | right 5, median first token 3.24 s, waits 0 |
| REA-045 | nemotron-3.5-super-vl:free: 8 requests at once | PASS | 4.5 | right 8, median first token 3.1 s, waits 0 |
