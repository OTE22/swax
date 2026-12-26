# Testing state

Resume from here. All results are in `test-results.json`, all bugs in `BUGS_AND_FIXES.md`, all open points in `BLOCKED_TESTS.md`.

- **Current phase:** 14, waiting for what is blocked
- **Limits:** free models only; destructive tests only in throwaway folders; no secrets in reports; PASS only for what was run
- **Environment:** Windows 11, swax 0.3.0, extension 0.1.12 (built, not installed), key for OpenRouter only

| Phase | State |
|---|---|
| 1 Discovery | done |
| 2 Command line | done; 15 commands only read by hand |
| 3 and 4 Real providers and models | OpenRouter done; 14 providers and 4 local servers BLOCKED |
| 5 Agent | done with two free models |
| 6 Security | done; needs a second reviewer |
| 7 VS Code | main features done; list of what is left in `BLOCKED_TESTS.md` |
| 8 Terminal and VS Code compared | same engine; masking, models, permissions seen in both |
| 9 Load | done up to 40 agents offline, 8 real requests at once |
| 10 Failures | done, but not a full disk |
| 11 Regression | see `REGRESSION_RESULTS.md` |
| 12 to 14 Evidence, fixes, verdict | done |

**Open bugs:** Voice with the default model (P2, waits for a library), two P4.

**Next:** keys for the other providers; Linux and macOS by hand (CI runs the automatic tests there); the VS Code points that are left; a second reviewer for `swarm/security`.

**To repeat:** each script in `scripts/` says at its top how to run it. `pty_*.py` and `workflow.py` need a Python with `pywinpty`. `build_report.py <results>` makes the tables again.
