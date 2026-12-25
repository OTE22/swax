# swax for VS Code

The [swax](https://github.com/OTE22/swax) coding agent in your editor.

- **Diffs** in the chat as swax edits, with line numbers and colours. Open any of them in VS Code's own diff editor, or undo a file.
- **Permissions**: see the exact edit or command, then press `1` to allow, `2` to allow for the chat, `3` to deny.
- **Thinking** shown live, then folded away.
- **Tokens**: how full the context is, what was read, written and thought, and the estimated cost where the price is known.
- **Plan**, live command output, and a list of the files changed in the chat.
- **Any model** swax supports, with a searchable list and the free ones marked.
- **Chats** are saved per folder and shared with swax in the terminal. Several can run at once.

## Start

1. Install swax: `npm install -g @ote22/swax`
2. Open a folder and click the swax icon in the side bar, or press `Alt+Shift+S`.
3. No API key yet? The panel offers to set one up.

## Handy

| | |
|---|---|
| `@` | mention a file |
| `/` | commands |
| Select code | it is sent along with your message |
| Paste or drop | attach an image |
| `Enter` while swax works | the message waits its turn. **Steer** tells swax now, **Edit** puts it back in the box, **Delete** drops it |
| Network icon | talk to friends' swax, ask their agents, or ask a group |
| Eye icon or `/mask` | hide personal data from the model, on or off |
| `Shift+Tab` | switch between Ask first, Auto-edit and Plan |
| `Esc` | stop |
| `Alt+↑` `Alt+↓` | jump between your messages |
| Pause after many steps | press **Continue**; the work so far is kept |
| Hover your message | copy it or use it again |
| Light bulb on an error | Fix with swax |

## Privacy

The extension itself sends nothing anywhere and has no telemetry. The Swax Network is off until you connect on its page; you approve every answer that leaves, and messages between friends are encrypted. It talks only to the swax program on your computer, which sends your messages and the code it reads to the model provider you chose. API keys stay in swax and never pass through the extension.

### Hide personal data from the model

Press the eye next to the message box. While it is on, the model gets placeholders such as `[[email-k7q2-1]]` instead of the real values. You, your files and your commands keep the real values, and answers are shown with them. The number beside the eye says how many values were hidden in this chat. It is off until you turn it on, and the choice is kept for every chat and window.

- **Hidden:** e-mail addresses, phone numbers, bank cards, IBANs, US social security numbers, API keys, and passwords in links or `NAME=value` lines; and names, addresses, birth dates and ID numbers where a column or label says what they are.
- **Not hidden:** names in ordinary sentences, and anything inside a picture. Add names, customers or project names to the `swax.maskWords` setting to hide them everywhere.
- What you sent before turning it on has already reached the model provider. Saved chats on your computer hold the real values.
- If it can't be turned on, for example because swax is too old, swax stops instead of sending your data unmasked.

## Build

`node --test test/` runs the tests. `node build.js` makes the `.vsix` file; install it with *Extensions: Install from VSIX...*. There are no dependencies.
