# Command line and slash commands

The installed `swax.exe` in a real Windows console (ConPTY). A PASS means that the expected text appeared.

<!-- table -->

| ID | Test | Status | Seconds | Seen |
|---|---|---|---|---|
| CLI-001 | (start) | PASS | 11.6 |  |
| CLI-002 | /export | PASS | 1.7 |  |
| CLI-003 | hello there | PASS | 2.5 |  |
| CLI-004 | /export notes.md | PASS | 1.7 |  |
| CLI-005 | /export --json out.json | PASS | 1.7 |  |
| CLI-006 | /export | PASS | 1.7 |  |
| CLI-007 | /export ../outside.md | PASS | 1.7 |  |
| CLI-008 | /sessions | PASS | 1.8 |  |
| CLI-009 | /sessions save my chat | PASS | 1.9 |  |
| CLI-010 | /sessions --all | PASS | 1.8 |  |
| CLI-011 | /cost | PASS | 1.7 |  |
| CLI-012 | /status | PASS | 1.8 |  |
| CLI-013 | /compact | PASS | 2.0 |  |
| CLI-014 | /rewind list | PASS | 1.6 |  |
| CLI-015 | /clear | PASS | 1.8 |  |
| CLI-016 | /resume latest | PASS | 1.8 |  |
| CLI-017 | /sessions delete my chat | PASS | 1.8 |  |
| CLI-018 | /pending | PASS | 1.8 |  |
| CLI-019 | /help /model | PASS | 1.7 |  |
| CLI-020 | /help nothing-here | PASS | 1.7 |  |
| CLI-021 | /help diff | PASS | 1.7 |  |
| CLI-022 | /exit | PASS |  |  |
| CLI-023 | (start) | PASS | 5.6 |  |
| CLI-024 | /model xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx | PASS | 9.6 |  |
| CLI-025 | /status | PASS | 1.7 |  |
| CLI-026 | xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx | PASS | 3.7 |  |
| CLI-027 | مرحبا كيف الحال | PASS | 1.9 |  |
| CLI-028 | /model test:second | PASS | 1.6 |  |
| CLI-029 | again | PASS | 1.9 |  |
| CLI-030 | /model nosuch:thing | PASS | 3.7 |  |
| CLI-031 | /tools | PASS | 1.7 |  |
| CLI-032 | /board | PASS | 1.6 |  |
| CLI-033 | /board add Task one | PASS | 1.7 |  |
| CLI-034 | /board post topic a note | PASS | 1.6 |  |
| CLI-035 | /board bogus | PASS | 1.7 |  |
| CLI-036 | /board clear | PASS | 1.6 |  |
| CLI-037 | /agents | PASS | 1.8 |  |
| CLI-038 | /todos | PASS | 1.7 |  |
| CLI-039 | /opik status | PASS | 12.7 |  |
| CLI-040 | /opik bogus | PASS | 1.7 |  |
| CLI-041 | /resume nosuch | PASS | 1.6 |  |
| CLI-042 | /effort | PASS | 1.7 |  |
| CLI-043 | /memory | PASS | 1.6 |  |
| CLI-044 | /exit | PASS |  |  |
| CLI-045 | (start) | PASS | 5.6 |  |
| CLI-046 | /net | PASS | 1.7 |  |
| CLI-047 | /net peers | PASS | 1.6 |  |
| CLI-048 | /net bogus | PASS | 1.7 |  |
| CLI-049 | /net off | PASS | 1.6 |  |
| CLI-050 | /net host 8799 | PASS | 1.7 |  |
| CLI-051 | /net on tester | PASS | 1.8 |  |
| CLI-052 | /net invite | PASS | 1.7 |  |
| CLI-053 | /net host off | PASS | 1.6 |  |
| CLI-054 | /chat | PASS | 1.7 |  |
| CLI-055 | /borrow | PASS | 1.6 |  |
| CLI-056 | /provider usage | PASS | 1.7 |  |
| CLI-057 | /provider list | PASS | 1.6 |  |
| CLI-058 | /provider test openrouter | PASS | 1.6 |  |
| CLI-059 | /list bogusprovider | PASS | 1.7 |  |
| CLI-060 | /skills | PASS | 1.6 |  |
| CLI-061 | /hooks | PASS | 1.7 |  |
| CLI-062 | /exit | PASS |  |  |
| CLI-063 | (start) | PASS | 11.9 |  |
| CLI-064 | /docker | PASS | 21.8 |  |
| CLI-065 | /sandbox | PASS | 5.3 |  |
| CLI-066 | /sandbox workspace | PASS | 1.8 |  |
| CLI-067 | /sandbox bogus | PASS | 1.7 |  |
| CLI-068 | /sandbox os | PASS | 1.8 |  |
| CLI-069 | /sandbox auto | PASS | 1.7 |  |
| CLI-070 | /update --method bogus | PASS | 1.8 |  |
| CLI-071 | /scratch | PASS | 1.7 |  |
| CLI-072 | /scratch clear-plan | PASS | 1.8 |  |
| CLI-073 | /context | PASS | 1.8 |  |
| CLI-074 | /diff --bogus | PASS | 1.8 |  |
| CLI-075 | /diff no/such/file.py | PASS | 1.9 |  |
| CLI-076 | /permissions allow bsh:x* | PASS | 1.8 |  |
| CLI-077 | /permissions allow bash:pytest* | PASS | 1.7 |  |
| CLI-078 | /permissions | PASS | 1.8 |  |
| CLI-079 | /doctor | PASS | 2.0 |  |
| CLI-080 | /mcp add echo E:/YT-AVB/SWARM-OF-AGENT/.venv/Scripts/python. | PASS | 9.4 |  |
| CLI-081 | /mcp | PASS | 1.7 |  |
| CLI-082 | /mcp remove echo | PASS | 1.7 |  |
| CLI-083 | /spawn w test | PASS | 1.8 |  |
| CLI-084 | /to w hi | PASS | 1.8 |  |
| CLI-085 | /close w | PASS | 1.7 |  |
| CLI-086 | /init | PASS | 1.6 |  |
| CLI-087 | /exit | PASS |  |  |
| CLI-088 | folder question: no: nothing runs | PASS |  | asked: True ran: 0 |
| CLI-089 | folder question: just Enter means no | PASS |  | asked: True ran: 0 |
| CLI-090 | folder question: once | PASS |  | asked: True ran: 1 |
| CLI-091 | folder question: once was only once; now always | PASS |  | asked: True ran: 1 |
| CLI-092 | folder question: not asked again | PASS |  | asked: False ran: 1 |
| CLI-093 | folder question: the file changed: asked again | PASS |  | asked: True ran: 0 |
| COM-001 | --version | PASS |  | 0.3.0 |
| COM-002 | -p, --json, --session, -c, -r with a wrong name | PASS |  |  |
| COM-003 | unknown option, wrong --permissions, --sandbox, --max-steps | PASS |  | exit 2 with a message |
| COM-004 | an unknown provider | PASS |  | says so |
| COM-005 | text piped in 13 s after the start is used | PASS |  | SWAX_STDIN_WAIT=30; without it swax waits 3 s and says that nothing came |
| COM-006 | --bench, --eval offline with a wrong suite | PASS |  |  |
| COM-007 | --update for real | NOT TESTED |  | would change this installation |
| COM-008 | --headless, --relay for a long time | NOT TESTED |  | only started, and refused without a key |
| COM-009 | read by hand after typing them in a real console: /plan /guardrails /web /swarm /merge /subagent /replay /bench /eval /steer /btw /followup /review /verbose /stop /autopilot | PARTIAL |  | right messages, but no fixed expected text |
