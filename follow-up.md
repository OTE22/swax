# Follow-up

## Swax Network: not production ready yet

Before calling it ready:

- [ ] Try it between two really different networks, for example a home connection and a phone hotspot: invite, join, accept, chat, and come back after the line broke. So far everything ran on one PC, also over iroh's public servers.
- [ ] Have someone else review the security fixes of 26 December 2026 (B-043 to B-075 in [BUGS_AND_FIXES.md](testing-report/BUGS_AND_FIXES.md)). The person who wrote the fixes also tested them. The same goes for the network fixes of 30 December 2026 (B-191 to B-200).
- [ ] The signature for joining does not name the relay. A dishonest relay that you join can use it at the same moment to join another relay as you: it can't read or sign anything, but you look online there and waiting notes go to it and are lost. This needs a change that old versions don't understand.
- [ ] A question to a topic carries no time, so a dishonest relay can show an old one again after a restart of swax.
- [ ] A relay opened for "here" (the same network) has no password: everybody in that network can join it.

Not measured yet: many hours of use, slow real networks, many people over iroh (at most 100 at once by design).

A relay on the open internet needs `wss://` and a proxy in front of it: someone with many identities and many addresses can still fill its places.

What was tested: [TESTING_STATE.md](testing-report/TESTING_STATE.md). What stays open in security: [SECURITY_AUDIT.md](testing-report/SECURITY_AUDIT.md).
