# Summary

**Verdict: NOT READY for production.** swax works well on this Windows computer. On Linux and macOS only the automatic tests were run (in CI, after the campaign). 14 providers and parts of VS Code are not verified.

- **23 problems found and fixed**, two of them critical: a project folder written by somebody else could run programs on the computer, as soon as swax started in it.
- **Real models:** two free models did all coding tasks. The results were run, not believed. No money was spent.
- **Broken servers:** in 25 of 25 cases swax ended cleanly and said what was wrong.
- **Load:** 40 agents at once, no memory left behind.
- **Regression:** 1,221 passed, 19 skipped, 0 failed; extension 61 passed.

| Area | PASS | PARTIAL | FAIL | BLOCKED | NOT TESTED |
|---|---|---|---|---|---|
| CLI | 93 |  |  |  |  |
| Workflow | 13 |  |  |  |  |
| Real models | 28 |  | 1 | 16 |  |
| Providers | 28 |  |  | 18 |  |
| Failures | 36 |  |  |  |  |
| Stress | 11 |  |  |  |  |
| Security | 12 |  |  |  |  |
| VS Code | 18 |  |  |  | 7 |
| Command line | 6 | 1 |  |  | 2 |
| Platforms |  |  |  | 1 | 1 |
| **All** | **245** | **1** | **1** | **35** | **10** |

The 1 FAIL is: after_cancel with nemotron-3.5-lightning:free. The model went on with the stopped answer; swax sent the right messages.

Start reading with `PRODUCTION_READINESS.md`, `SECURITY_AUDIT.md` and `BLOCKED_TESTS.md`. To go on with the work: `TESTING_STATE.md`.
