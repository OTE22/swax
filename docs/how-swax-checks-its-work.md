# How swax checks its work

[← All guides](README.md)

A model can say "done" when it is not. So swax does not rely on the word of the model. This page shows what it checks by itself.

![One task, step by step](images/how-it-works.png)

- [Before anything runs](#before-anything-runs)
- [It tries what it built](#it-tries-what-it-built)
- [You see the real test result](#you-see-the-real-test-result)
- [A second look](#a-second-look)
- [It asks when it is unsure](#it-asks-when-it-is-unsure)
- [It notices when it goes in circles](#it-notices-when-it-goes-in-circles)
- [Your files and your older tests are protected](#your-files-and-your-older-tests-are-protected)
- [Your own checks](#your-own-checks)

## Before anything runs

Every file swax writes is laid out and checked first, with language servers for about 30 languages. In VS Code the editor's own servers and formatters do it. In the terminal it is those on your computer, or the language's own formatter and syntax check.

- **The style is the project's:** its `.editorconfig`, its formatter settings, its other files. In a file that was already there, only the changed lines are touched.
- **No pointless runs:** if a changed file still has an error, so that a run can only fail, swax holds the run back once and shows the model the errors.
- `/lsp` shows the servers, and `/lsp install typescript` gets one into `~/.swax/servers`. swax never starts a server that lies in the project.
- `SWAX_LSP=off` turns all of this off.

## It tries what it built

Before swax says that it is finished, it is asked once to try what it changed: pages in a browser, other code with its tests or by running it. If that was not possible, it has to tell you. It is also asked when its last tests still fail, when points of its plan are open, and when it changed the code behind an app with pages without opening one.

**Pages** are opened in the Chrome, Edge, Chromium or Brave you already have, without a window, and with an empty profile that is thrown away. swax clicks and types with real input, and reports:

- what the page shows, errors, and requests that failed;
- buttons that do nothing, or that something covers;
- pages that scroll sideways, and text that comes out garbled;
- why a form was not sent: which field, and what the browser asks for.

A picture of the page is kept in `.agent/scratch`. Only `localhost` and `.html` files of the project can be opened. Nothing is downloaded. `SWAX_BROWSER` names another browser.

**In your own browser:** with the `ego-browser` skill, swax works in your ego lite browser. On Windows it first makes sure that there is a window you can watch.

## You see the real test result

<p><img src="images/tests-pass.png" alt="The answer, and below it the line with the test result" width="620"></p>

The line below the answer (`Tests: 1 failed, 11 passed`) comes from swax, not from the model. `Tests: not run` means just that. In `swax -p --json` it is the field `tests`.

**A plan says how each step is checked.** An open step can't leave the plan without a reason that you see.

## A second look

After a change, a fresh helper that has only your words and the change reads it and tries it. It looks for a wish that was left out, the same mistake in the function next to it, and cases nobody thought of. What it finds, swax checks and repairs before it answers.

- It costs some tokens and time in each turn that changes code. `SWAX_REVIEW=off` turns it off.
- Outside of full access the helper only reads, so it never adds questions about commands.
- What it spends counts towards the cap of your message.
- You can measure how good it is: `/eval run reviewer` shows a model 20 changes with a known answer.

## It asks when it is unsure

<p><img src="images/question.png" alt="A question with answers to click" width="620"></p>

Click an answer, press its number, or write your own. **Skip** lets swax choose. It works with every model.

## It notices when it goes in circles

After 3 changes with the same tests still failing it has to make a new plan. After 6 it asks you. After 9 it pauses when nobody is there to ask.

## Your files and your older tests are protected

- **"Clean this up" does not cost you your files.** Before the first command of a turn swax notes what lies in the folder, and copies papers, lists, notes and data that git does not have to `.agent/scratch`. If one of them is gone afterwards, swax is told at once and has to bring it back or tell you.
- **Older tests are not bent.** If a line that an older test expected is gone, swax has to show that you asked for that. If not, it puts everything back and asks you which of the two holds.
- **Nothing is sent twice after a crash.** Before a push, a deploy, a mail or another step that reaches out of the folder, swax writes down what it is about to do. If it is cut off there, the next swax in this folder tells you, and looks whether it happened before it does it again.

## Your own checks

`/gates` names commands that must pass after every change, such as a linter or your tests. swax runs them by itself and repairs what fails. `/gates init` makes a first list. See [/gates](commands.md#gates).
