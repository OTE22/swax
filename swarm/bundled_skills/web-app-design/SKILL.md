---
name: web-app-design
description: Design and build a web application that people can really use - from the wish to the data, the rights, the API, the screens with all their states, the errors, the safety and the proof in a browser. Use when the user wants a new web app, a new area of one, or asks how an app should be built or structured. For the look alone use web-design-engineer, for attacks on it web-pentest.
---

# Web application design

An app fails its users less often by its look than by what nobody thought of: the empty list, the second click, somebody else's
record, the service that is down. This is the order in which to think, so that these are decided before the code is written.

Write the outcome of steps 1 to 4 in `plan.md` in short lines. A small change needs only the steps it touches.

## 1. What is it for

Answer in one line each, from the user's words. Ask (`ask_user`) only when two answers lead to different apps.

- Who uses it, and with which rights? (visitor, member, staff, admin, a second company)
- What are the three things they do most? Each of them is a path from the first screen to "done".
- What must never happen? (booked twice, money lost, a patient's data shown to another)
- What is already there? Existing code, framework, database and style win over your own taste.

Take the plainest stack that does it. One server that makes its pages and keeps its data in SQLite or PostgreSQL is right for most small
and middle-sized apps. A separate front end, a queue, a cache or a second service needs a reason that you can say in one sentence.

## 2. The data first

- One table for each thing, with its real rules **in the database**: `NOT NULL`, `UNIQUE`, `CHECK`, foreign keys and what happens on delete.
  A rule that stands only in the page or in an `if` is broken by two requests at the same moment.
- Money as whole cents (or a decimal type), never as a float. Times in UTC, shown in the user's zone. A date without a time stays a date.
- Every record that belongs to somebody has the owner in it. That column is in every query, not only in the check before it.
- What changes state (draft, paid, cancelled) gets a written list of allowed steps.
- What people made is not simply erased: a mark "deleted at", or a question with the name of the thing in it.
- Changes of the tables go through migrations that also run on a database with old rows in it.

## 3. Rights and the API

Make this table for every route before you write it:

| Route | Who may | Whose data | Wrong input | Second time |
|---|---|---|---|---|
| `POST /bookings` | members | own | 422 with the field | the same booking, no second one |

- The server decides, each time. Hiding a button is no protection.
- Take only the fields you expect, never the whole body into the record (`role`, `owner_id`, `price` come from the server).
- Somebody else's record answers like one that does not exist (404).
- Errors have one form everywhere: a code, a sentence for people, the field it is about. No stack trace, no SQL, no path.
- Lists have a limit and pages from the first day. What costs money or sends mail has a limit per person.
- An action that must not happen twice (pay, book, send) gets a key or a unique rule, and is one transaction.
- Every call to another service has a time limit, and a plan for "it does not answer". Never keep a transaction open meanwhile.

## 4. The screens

For each screen decide all of its states. The first is the one everybody builds:

| State | What the person sees |
|---|---|
| full | the data; the thing they came for is first, one main button |
| empty | why it is empty and the button for the first one |
| loading | the frame at once; no jumping when the data comes |
| wrong input | the text at its field, in plain words; what they typed is still there |
| failed | what happened, whether something was saved, what to do now |
| not allowed / logged out | a way in, and afterwards back to this place |
| very much / very long | 1,000 rows, a name with 80 letters, a phone 390 wide |

- Use the words of the people who work with it, not the names of your tables. A button says what it does: "Book the appointment", not "Submit".
- Real elements: `<button>`, `<a href>`, `<label for>`, `<table>`, `<dialog>`. Then the keyboard, screen readers and the phone work without extra code.
- Forms work with Enter, show which fields are needed, use the right input type, and block the button while they are sent.
- What can't be undone asks first and names the thing. Everything else can be undone or changed.
- One spacing step (4 or 8 px), two or three sizes of text, one accent colour, contrast of at least 4.5:1, visible focus. Colour is never the only sign.
- The address changes with the view, so that back, reload and a link sent to a colleague work.

## 5. Build it in thin slices

1. The smallest path through everything: one table, one route, one page, one test. Run it.
2. Then one wish after the other, each with its data, route, page, states and test. Run it after each.
3. Rules live in one place (a function, the database), not in each route.
4. Settings and keys come from the environment, with an `.env.example`. The app says at its start what is missing.
5. A log line for each failure with what is needed to find it, without passwords, keys or personal data.

Passwords: a slow hash made for it (argon2, bcrypt, scrypt) from a known library. Sessions: `HttpOnly`, `Secure`, `SameSite`, a new one at
login, gone on the server at logout. Queries with parameters, texts escaped by the template. State is never changed by a GET, and forms are safe
against requests from other sites. Uploads: size, kind and a name of your own.

## 6. Prove it

Start it with `bash_background` on a free port with invented data, and go through it with `open_page` like the person it is for:

- Each of the three main paths from the start to the end, and a reload after it: is it really saved?
- Each form empty, wrong, very long, sent twice quickly.
- As a second user: ask for the first one's records by their address. As a visitor: the same.
- The other service switched off. The database empty. Then with 1,000 rows.
- At width 390 and with the keyboard only.
- The errors in the browser's console and in the server's log.

Repair what you find, write a test for what can break again, stop the server.

## 7. Hand it over

Tell the user in a few lines: how it is started, what it can do, what you tried and with which result, what is **not** done or not safe yet
(for example "no backup", "mail is only written to the log"), and which decisions you took for them. The README says how to start it from nothing.

## Read next

- `api-design` for a larger API, `database-migrations` for changes of a database in use, `docker-patterns` and `deployment-patterns` for getting it out.
- `web-design-engineer` or `frontend-design` for the look, `accessibility` for everybody being able to use it.
- `owasp-audit`, `api-audit` and `web-pentest` before strangers get to it, `business-logic-testing` where money or places are given out.
- The skill of the framework, when there is one (`fastapi-patterns`, `django-patterns`, `nextjs-turbopack`, `laravel-patterns`, ...).
