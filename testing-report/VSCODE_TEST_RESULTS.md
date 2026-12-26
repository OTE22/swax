# VS Code

A real VS Code window (portable copy) with the extension 0.1.12 and a stand-in for Anthropic's server that keeps every byte it gets. The steps are not a script of this repository: they need that portable copy.

<!-- table -->

| ID | Test | Status | Seconds | Seen |
|---|---|---|---|---|
| VS -001 | starts, 56 commands listed | PASS |  |  |
| VS -002 | permission card: the file is not written before Allow | PASS |  |  |
| VS -003 | Allow writes the file | PASS |  | made.txt holds the text |
| VS -004 | Deny: the command is not run and the model is told | PASS |  | [Permission denied: denied by client] |
| VS -005 | Stop ends an answer | PASS |  | reason cancelled, not busy |
| VS -006 | an answer cut at the length limit says so and offers Continue | PASS |  | max_tokens |
| VS -007 | a refused key: plain message, without the key | PASS |  | [your key] |
| VS -008 | auto-edit mode edits without a question; the change is listed | PASS |  | 1 added, 1 removed |
| VS -009 | switching the model: the request names the new model | PASS |  | claude-opus-4-6 on the wire |
| VS -010 | new chat, two chats at once | PASS |  | both busy, both answering |
| VS -011 | history list | PASS |  |  |
| VS -012 | restart in the middle of two answers, then go on | PASS |  |  |
| VS -013 | a reopened chat marks an answer that was cut off | PASS |  | both notes are in the reopened chat |
| VS -014 | Arabic message | PASS |  |  |
| VS -015 | selected lines reach the model | PASS |  | app.py:1-2 |
| VS -016 | context view with percentages, dark and light | PASS |  | 2 openings, 2 requests |
| VS -017 | data masking: nothing private on the wire | PASS |  | 14 requests, 11 files; a birth date found and fixed after it |
| VS -018 | memory of the extension host | PASS |  | 161 MB |
| VS -019 | diff viewer: reject a change | NOT TESTED |  |  |
| VS -020 | unsaved changes in the editor | NOT TESTED |  |  |
| VS -021 | several workspace folders, switching them | NOT TESTED |  |  |
| VS -022 | fresh installation on a clean computer | NOT TESTED |  |  |
| VS -023 | large workspace, 50 open tabs | NOT TESTED |  |  |
| VS -024 | activation time | NOT TESTED |  | not measured alone |
| VS -025 | Voice with a microphone | NOT TESTED |  | the default model probably returns nothing: sherpa-onnx 2.0.4 can't read it yet |
