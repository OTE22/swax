# Follow-up

## Swax Network: not production ready yet

Before calling it ready:

- [ ] Try it between two really different networks, for example a home connection and a phone hotspot: invite, join, accept, chat, and come back after the line broke. So far everything ran on one PC, also over iroh's public servers.
- [ ] Have someone else review the security fixes of 26 December 2026 (B-043 to B-059 in [BUGS_AND_FIXES.md](testing-report/BUGS_AND_FIXES.md)). The person who wrote the fixes also tested them.

Not measured yet: many hours of use, slow real networks, many people over iroh (at most 100 at once by design).

A relay on the open internet needs `wss://` and a proxy in front of it: someone with many identities and many addresses can still fill its places.

What was tested: [TESTING_STATE.md](testing-report/TESTING_STATE.md). What stays open in security: [SECURITY_AUDIT.md](testing-report/SECURITY_AUDIT.md).
