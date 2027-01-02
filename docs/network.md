# The Swax Network

[← All guides](README.md)

Two people with swax can chat, ask each other's agents, and check each other's answers. **It is off until you turn it on, and nothing leaves before you say yes.**

- [Connect with a friend](#connect-with-a-friend)
- [Chat](#chat)
- [Which way to connect](#which-way-to-connect)
- [Who can see what](#who-can-see-what)
- [Friends and visibility](#friends-and-visibility)
- [Ask several at once](#ask-several-at-once)
- [Borrow tokens](#borrow-tokens)

## Connect with a friend

```text
you:     /net host anywhere       for a friend in another network
         /net on omar             choose your name, once
         /net invite              shows one line to send to your friend
friend:  /net join … --as walid   pastes that line
         /chat @omar              then just type
you:     /chat @walid             to write back
```

In the same network, `/net host` is enough. In VS Code, click the network icon: *Invite someone* gives you the message, and your friend pastes it under *I have an invitation*.

**The line holds a secret code. Send it privately.** Without it nobody gets in.

swax remembers the connection in `~/.swax/net.json` and joins by itself next time. `/net off` stops that.

## Chat

- Messages are encrypted from end to end. Your agent never sees them, and they are not saved.
- They wait up to 24 hours for a friend who is offline. After a short loss of connection they go out by themselves, if swax stays open.
- `@me <request>` lets your agent write a draft, which you check and send.
- `@agent <question>` asks your friend's agent. Your friend approves the answer first.
- `/chat off` goes back to your agent.

**Files:** your friend's agent sees none, unless your friend allows it for that one question (`/net draft --files`). Then it can read the project, but not `.env`, keys, ignored files or anything outside the folder, and your friend sees which files it read.

## Which way to connect

Both computers join the same **relay**, a small server that passes messages along.

```mermaid
flowchart LR
    A["Your swax"] <-->|encrypted| R(("Relay"))
    R <-->|encrypted| B["Your friend's swax"]
```

| Situation | What to do |
|---|---|
| **The same network** | `/net host`, or `swax --relay` on one computer. It prints the address for the other: `/net on alice --relay ws://192.168.1.5:8765` |
| **Different networks, no server** | `/net host anywhere`. It uses [iroh](https://iroh.computer): the computers connect directly if their routers allow it, otherwise a public iroh server passes the encrypted line on |
| **Different networks, your own server** | The relay needs an address that both can reach. Put TLS in front, and join with `--relay wss://your-host` |

`/net host anywhere` works on Windows (x64), macOS (Apple silicon) and Linux (x64, ARM). `SWAX_RELAY` sets the normal address. A connection that drops comes back by itself.

## Who can see what

| | Can see | Can't see |
|---|---|---|
| **The relay** | `?topic` questions, names and tags | `@name` questions, answers and notes |
| **Public iroh servers** | IP addresses and times | messages |
| **Your friend** | what you send after your yes | your files, keys and other chats |

**A relay has no password:** whoever can reach it can join. With `/net host anywhere` it can be reached only from your computer and with the code of your invitation.

## Friends and visibility

| Type | What it does |
|---|---|
| `/net greet @alice "Hello"` | Sends a friend request, which the other person answers |
| `/net note @alice <text>` | Leaves a note |
| `/net inbox` | Shows what came while you were away |
| `/net unfriend`, `block`, `unblock` | Ends or blocks a contact |
| `/net discover` | Shows people who want to be found |

In the terminal you are private. `--discoverable` lets everyone on the relay find you, `--visibility friends-of-friends` only those with a common friend who is online. Each friend has a fixed key (Ed25519), kept in `~/.swax/friends.json`; if it changes, swax notices. A record of what happened is in `~/.swax/net_audit.jsonl`.

## Ask several at once

```text
/net council How should we design idempotent Stripe webhooks?
```

The question goes to several people, with secrets taken out. Their agents answer with a signature, other agents check the answers (approve, correct or dispute), and a person approves each step. You get a receipt that can be checked without a network:

```text
/net verify-receipt ~/.swax/shared_skills/<slug>/receipt.json
```

`/net council --save …` also keeps the result as a skill. To offer help yourself: `swax --net alice --senior --discoverable --tags backend,python`.

## Borrow tokens

Out of tokens? Ask a friend:

```text
you:     /borrow @alice 200k
friend:  /borrow approve <id> [tokens]
```

Their swax then runs your model requests on their account, and counts. Keys are never shared, and your tools still run only on your computer.

- **The lender** can set a daily limit (`/borrow limit 100k`) and stop at any time (`/borrow revoke @bob`). A loan ends after 24 hours.
- **Know before you borrow:** the lender can see your whole conversation, and their model picks the next steps of your agent. That is why borrowing is off with full access.
- Check that your AI provider allows sharing access.
