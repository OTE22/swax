# Load

One process, an offline model, real tools. For real requests at the same time see REAL_MODEL_TEST_RESULTS.md. NOT TESTED: many hours, very large projects, a full disk.

<!-- table -->

| ID | Test | Status | Seconds | Seen |
|---|---|---|---|---|
| STR-001 | 1 agents at once, each 3 model calls and 2 tools | PASS | 0.2 | {'turns_per_second': 5.1, 'cpu_seconds': 0.08, 'rss_mb': 105.3, 'handles': 202} |
| STR-002 | 2 agents at once, each 3 model calls and 2 tools | PASS | 0.35 | {'turns_per_second': 5.7, 'cpu_seconds': 0.16, 'rss_mb': 106.3, 'handles': 210} |
| STR-003 | 5 agents at once, each 3 model calls and 2 tools | PASS | 0.73 | {'turns_per_second': 6.9, 'cpu_seconds': 0.38, 'rss_mb': 109.1, 'handles': 234} |
| STR-004 | 10 agents at once, each 3 model calls and 2 tools | PASS | 1.43 | {'turns_per_second': 7.0, 'cpu_seconds': 0.75, 'rss_mb': 115.0, 'handles': 274} |
| STR-005 | 20 agents at once, each 3 model calls and 2 tools | PASS | 3.34 | {'turns_per_second': 6.0, 'cpu_seconds': 1.83, 'rss_mb': 122.0, 'handles': 322} |
| STR-006 | 40 agents at once, each 3 model calls and 2 tools | PASS | 6.14 | {'turns_per_second': 6.5, 'cpu_seconds': 3.5, 'rss_mb': 135.9, 'handles': 402} |
| STR-007 | 150 turns in one chat | PASS |  | {'first_ms': 103, 'last_ms': 255, 'messages': 903, 'context': 38616, 'rss_mb': [135.9, 134.8], 'handles': [402, 245]} |
| STR-008 | 100 agents made and dropped | PASS |  | {'rss_handles_threads': [[135.1, 245, 14], [135.1, 245, 14], [135.0, 243, 14], [135.0, 243, 14]]} |
| STR-009 | stopped 25 times quickly, then goes on | PASS | 3.2 | {'stopped': 25} |
| STR-010 | reads a 6 MB file without flooding the context | PASS | 0.2 | {'context': 8686} |
| STR-011 | a 100 KB message with masking on | PASS | 1.22 | {} |
