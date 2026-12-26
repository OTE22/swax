# Testing state

Resume from here. All results are in `test-results.json`, all bugs in `BUGS_AND_FIXES.md`, all open points in `BLOCKED_TESTS.md`.

- **Current phase:** 14, waiting for what is blocked
- **Limits:** free models only; destructive tests only in throwaway folders; no secrets in reports; PASS only for what was run
- **Environment:** Windows 11, swax 0.3.0, extension 0.1.17 (installed), key for OpenRouter only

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

**Open bugs:** two P4.

**Next:** keys for the other providers; Linux and macOS by hand (CI runs the automatic tests there); the VS Code points that are left; a second reviewer for `swarm/security`.

**To repeat:** each script in `scripts/` says at its top how to run it. `pty_*.py` and `workflow.py` need a Python with `pywinpty`. `build_report.py <results>` makes the tables again.

## Swax Network, 26 December (extension 0.1.13)

New: a network can be opened for friends in other networks over iroh, and the Network page has new start and friends screens.

| Way | Tried | Result |
|---|---|---|
| Own relay, same network, no iroh | network tests; two swax programs with two real pages in Chrome: invite, join, accept, chat, host restarts, friend returns | passed |
| iroh | `tests/test_iroh_line.py` (24, one over the internet with `SWAX_TEST_INTERNET=1`); the same two pages over iroh's public servers, also a renewed code | passed, on one PC |
| iroh not installed | hosting for the own network works; "anywhere" says what is missing | passed |

Full suite on Windows: 1,253 passed, 23 skipped, 0 failed. The terminal test of iroh was added after it and passed. Extension: 62 passed.

**Not tested, so the network is not ready for production:** two PCs in two different networks; a security review by a second person.

**Many people on one relay** (`trials/relay_load.py`, everything on one PC, real swax nodes, each writes every 3 s for 15 s):

| People | Connected in | Messages | Lost | Out of order | Arrives (half / worst) | Relay: one core / memory |
|---|---|---|---|---|---|---|
| 200 | 0.6 s | 1,000 | 0 | 0 | 2 / 39 ms | 3% / 46 MB |
| 496 | 1.2 s | 2,480 | 0 | 0 | 6 / 941 ms | 9% / 70 MB |
| 1,000 | 2.1 s | 5,000 | 0 | 0 | 21 / 901 ms | 19% / 110 MB |

After the security fixes (B-043 to B-051): full suite on Windows 1,324 passed, 23 skipped (one test failed over a changed sentence, corrected and run again); 200 people again without loss; the two pages with and without iroh passed; old (0.1.13) and new swax tried together in four combinations: friends, question, note and direct data work.

After two more scans (B-052 to B-059): full suite on Windows 1,461 passed, 24 skipped, 0 failed. On GitHub it passed on Linux, with the test that a folder's own `unshare` is not started. After B-060 to B-063: 1,472 passed, 25 skipped, 0 failed on Windows. After B-064 and B-065: 1,486 passed, 25 skipped, 0 failed. Search by meaning, measured with the real model (18 questions, 14 files of swax): the right file first 16 times, among the first five 17 times; pieces that overlap by five lines gave the same result. After B-066 to B-069: 1,493 passed, 26 skipped, 0 failed on Windows with Python 3.14; the network, loan, helper and editor tests also with 3.11.  After B-070 to B-075: 1,540 passed, 26 skipped, 0 failed; the questions in a real Windows terminal 9 of 9 (`scripts/pty_ask.py`); extension 67 passed.

After B-066 to B-078: full suite on Windows 1,541 passed, 26 skipped, 0 failed; extension 67 passed. The B-076 fix (commit 2c8957a) passed on GitHub on Windows, Linux and macOS with Python 3.11 and 3.14. The commands of the extension were used in a real VS Code window with a free model.

After B-079 to B-082: full suite on Windows 1546 passed, 26 skipped, 0 failed; extension 70 passed; /compact tried in a real VS Code window.

After B-083 to B-089: full suite on Windows 1555 passed, 26 skipped, 0 failed; extension 70 passed; a small, a big (17,000 characters) and a very big prompt (286,000 characters) and about 75 commands tried in a real VS Code window with a free model.

After B-090 to B-098: full suite on Windows 1591 passed, 26 skipped, 0 failed; extension 71 passed; the changed tests also with Python 3.11. Found while a free model built a whole web app from a 10,400-character prompt in a real VS Code window; the size of the model, `/context 200k`, `/context auto` and a summary in parts were tried there and with the real model.

The waits with 500 and more also contain the work of all the simulated people on the same PC. Not measured: hours of use, slow real networks, many people over iroh (at most 100 at once by design).

After B-099 to B-104: full suite on Windows 1629 passed, 26 skipped, 0 failed; extension 76 passed; the new tests also with Python 3.11. About 85 commands with real arguments were tried on a real web app in a VS Code window with free models.
