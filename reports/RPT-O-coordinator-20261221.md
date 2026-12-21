# Issue #219 — coordinator fixture core

## Scope and ownership

Implemented only under O-owned `src/assistant/hands/` and `tests/test_o_*.py`. Synced `origin/main` first; it matched the branch base (`a6c2ca4`). No watcher, browser, account, live transport, deployed service, or cross-owner files were changed. Issue #218 remains a separate H-owned fail-dark watcher fix; this work neither uses nor enables that watcher. No wiring handoff is required for this isolated prototype; a live adapter will require separate ownership review and design.

## Contract

`core.py` defines explicit owner arming, exactly two fixed tab identities, bounded count/rate and mandatory expiry; it emits only relay proposals for the other already-bound tab. It has no API for changing rules, making external actions, or spending. Input state ambiguity, unknown identities, login/permission/credential prompts, state changes, and message/rate caps pause. Content is never copied into in-memory records. Duplicate sends are single-claim; uncertain acknowledgments stop without retry; restart reconciliation is explicitly paused. `FakeTransport` is an inert local test double.

The phrase checks are intentionally not treated as an instruction-security classifier. Safety claims are limited to the fixed data/control separation and absence of a live adapter. No independent DOM/tab identity oracle, real send/readback, durable recovery, real browser, laptop stop binding, or unattended-run proof exists. This is fixture-only, not evidence that Arena automation is possible or safe.
