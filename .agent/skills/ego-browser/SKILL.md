---
name: ego-browser
description: Use this skill whenever a task needs a web browser - opening websites, reading or extracting page content, clicking, filling forms, taking screenshots, or testing a web app. Actions are made easy to follow when the user opens the task space in ego lite. Call read_skill("ego-browser") before the first browser step.
metadata:
  version: "2.3.0-swarm-watch"
  date: "2026-12-19"
  upstream: "ego-browser skill (run `ego-browser skill` for the full guide)"
---

# ego-browser (Windows, visible "watch mode")

ego-browser is a real Chromium window on the user's screen that you control with small
JavaScript scripts. Each run of a script is called a **round**.

**The user is WATCHING the browser with their own eyes.** Every action must be visible
and easy to follow: bring the window to the front, move the cursor with a caption, type
like a human, pause briefly between steps, and leave the result open at the end.

## How to run a round (IMPORTANT)

The `bash` tool runs commands in **Windows cmd.exe**. Heredoc (`<<'EOF'`) does NOT work.
Always do exactly these two steps:

1. Write the script with the `write_file` tool to a new `.mjs` file in
   `E:/YT-AVB/SWARM-OF-AGENT/.ego/`, e.g. `E:/YT-AVB/SWARM-OF-AGENT/.ego/round-01.mjs`.
   Use a new file name for every round (`round-02.mjs`, `round-03.mjs`, ...).
2. Run it with the `bash` tool:

   ```
   ego-browser nodejs < E:\YT-AVB\SWARM-OF-AGENT\.ego\round-01.mjs
   ```

Script rules:
- Top-level `await` works. Do not wrap code in an async function.
- Use `console.log(...)` to see results. Only printed output comes back to you.
- Use absolute paths with forward slashes inside scripts (`C:/...`, `E:/...`).
- `process.env` is empty. Write values directly into the script.

## Watch-mode rules (always follow)

1. **Start every round with** `await page.cdp("Page.bringToFront");` so your page is the active tab
   in the task space. Do NOT try to show, move or resize ego lite windows from the shell; agent
   windows are hidden on purpose and forcing them visible only shows a blank white frame.
2. **Every click, hover and mouse action gets a `label`** (3-6 words). It is shown next to the
   agent cursor so the user sees what you are doing:
   `await page.click("@5", { label: "open search box" });`
3. **Type like a human:** click the field (with a label), then
   `await page.keyboard.type("text", { delay: 80 });`. Use `page.fill()` only for very long text.
4. **Pause so the user can follow:** after each important step (page opened, text typed,
   result shown) add `await page.waitForTimeout(800);`. Keep pauses between 500 and 1500 ms.
5. **Leave the result on screen:** finish with `await task.finish({ keep: ["p1"] });`
   (keep the page that shows the result). Use `keep: []` only if the user asks to close it.
   **Call `finish()` in its OWN final round, only after you have already printed and checked
   the answer.** After `finish()` the space is locked and you cannot read the page again.
6. **Never guess selectors.** Open the page and print `page.snapshot()` first.
   - Refs like `@5` are valid **only in the same round** as the snapshot that produced them.
     In a later round they are stale (`Stale ref` error).
   - So in the next round use the `loc=...` value from the snapshot line instead, e.g.
     `loc=css:textarea[name="q"]` or `loc=role:link[name="Read"]`.
   - If the element has no `loc=`, take a new `page.snapshot()` at the start of that round
     and use the fresh `@ref` in the same round.
7. **Reading article text:** do not use `document.querySelector("p")` (it often hits a notice).
   Pick the main content, e.g. `#mw-content-text p` on Wikipedia, or `main p`, `article p`,
   and skip short or empty paragraphs.

## Example

Round 1 - create the space, open the page and look at it:

```js
const task = await createTaskSpace("search demo");
const page = task.page("p1");
await page.cdp("Page.bringToFront");
await page.goto("https://duckduckgo.com");
await page.waitForTimeout(800);
console.log(await page.snapshot());
```

Round 2 - act using the `loc=` from the snapshot (not the `@ref`, which is now stale):

```js
const task = await useTaskSpace("search demo");
const page = task.page("p1");
await page.cdp("Page.bringToFront");
await page.click("loc=css:textarea[name=\"q\"]", { label: "click the search box" });
await page.keyboard.type("ego lite browser", { delay: 80 });
await page.waitForTimeout(800);
await page.keyboard.press("Enter");
await page.waitForURL(/[?&]q=/, { timeout: 15000 });
await page.waitForTimeout(1000);
console.log(await page.title());
console.log(await page.snapshot());
```

Round 3 - only after the answer is printed and correct, finish and keep the page visible:

```js
const task = await useTaskSpace("search demo");
await task.finish({ keep: ["p1"] });
```

## Core rules

- One goal = one task space. `createTaskSpace(name)` in round 1, then `useTaskSpace(name)`
  with the **same name** in later rounds (variables do not survive between rounds).
  If `createTaskSpace` fails with `EGO_TASK_SPACE_NAME_IN_USE`, pick a new name.
- `createTaskSpace()` already gives you page `p1`. Use `page.goto()` on it; do not open extra pages.
- Do not use Playwright APIs like `locator()`, `getByRole()`, `expect()`. Use only the API below.
- Never close pages marked `(user)`.
- Login, CAPTCHA or 2FA you have no credentials for: call `await task.handOff()`,
  end the round, and tell the user what to do in the browser window. Never guess passwords.
- When the goal is done, finish (rule 5 above), then answer the user.
- If any output says **"Please complete the onboarding process first"**, STOP immediately. Do not retry
  or investigate. Tell the user to finish the ego lite setup window, then open a new terminal and run the agent again.
- cmd.exe has no Unix tools (`head`, `grep`, `ls`, `cat`). Use `dir`, `type`, `findstr` instead.

## Most-used API

| Need | Code |
| --- | --- |
| Bring window to front | `await page.cdp("Page.bringToFront")` |
| Open URL | `await page.goto("https://...")` (already waits for load) |
| See the page | `console.log(await page.snapshot())` (viewport) / `page.snapshot({ scope: "full_page" })` |
| Click | `await page.click("@21", { label: "..." })`, `page.click("text=Sign in", { label: "..." })` |
| Hover / point at | `await page.hover("@12", { label: "first result" })` |
| Type visibly | `await page.keyboard.type("hello", { delay: 80 })`, then `await page.keyboard.press("Enter")` |
| Scroll visibly | `await page.mouse.move(400, 400)`, then `await page.mouse.wheel(0, 600, { label: "scroll down" })` |
| Pause for the user | `await page.waitForTimeout(800)` |
| Wait for change | `await page.waitForURL(...)`, `await page.waitForSelector("...", { state: "visible" })` |
| Extract data | `await page.evaluate(() => [...document.querySelectorAll("h2")].map(e => e.textContent.trim()))` |
| Screenshot | `await page.screenshot({ path: "E:/YT-AVB/SWARM-OF-AGENT/.ego/shot.png" })` |
| URL / title | `await page.url()`, `await page.title()` |

Refs like `@21` come from the latest snapshot. After the page changes, take a new snapshot.

The last line of every round shows the task space state, e.g.
`[7 "search demo" ready: p1 "DuckDuckGo"]`. `ready` = keep using it.

## Need more?

Run `ego-browser skill` with the `bash` tool for the full official guide
(popups, uploads, downloads, iframes, CDP, troubleshooting). Inside a script,
`help("page.click")` prints the exact signature of any API.
