# Regression

| Run | Passed | Skipped | Failed |
|---|---|---|---|
| Before the campaign | 1,073 | 19 | 0 |
| After the first security fixes | the rest | | 7 |
| After more fixes | the rest | | 4 |
| **Last run, all four parts** | **1,221** | **19** | **0** |
| Extension (`node --test`) | 61 | 0 | 0 |

The 11 failures on the way were looked at one by one. Two showed a mistake in the new code, which was fixed. Seven tests used a project's own files without the new question and now say that the folder is trusted. One expected a model with a price to be free because of its name, one expected a vaguer message. No check was made weaker.

Two tests for B-005 and B-017 were added after the last full run and pass on their own.

**Skipped:** 19 tests need Linux, macOS, Docker or another program that is not here.
**Line coverage:** not measured. The `coverage` package is not installed.

**CI, after the campaign (pull request 1):** the first run failed on all three systems and found B-022 to B-025, plus tests that only fitted Windows or depended on speed. The current state of Windows, Linux and macOS with Python 3.11 and 3.14 is on the pull request.
