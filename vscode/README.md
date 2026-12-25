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
| `Shift+Tab` | switch between Ask first, Auto-edit and Plan |
| `Esc` | stop |
| `Alt+↑` `Alt+↓` | jump between your messages |
| Pause after many steps | press **Continue**; the work so far is kept |
| Hover your message | copy it or use it again |
| Light bulb on an error | Fix with swax |

## Privacy

The extension itself sends nothing anywhere and has no telemetry. The Swax Network is off until you connect on its page; you approve every answer that leaves, and messages between friends are encrypted. It talks only to the swax program on your computer, which sends your messages and the code it reads to the model provider you chose. API keys stay in swax and never pass through the extension.

## Build

`node --test test/` runs the tests. `node build.js` makes the `.vsix` file; install it with *Extensions: Install from VSIX...*. There are no dependencies.
