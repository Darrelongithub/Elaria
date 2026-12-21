# Issue #219 — coordinator fixture core

## Scope and ownership

Implemented only under O-owned `src/assistant/hands/` and `tests/test_o_*.py`. Synced `origin/main` first; it matched the branch base (`a6c2ca4`). No watcher, browser, account, live transport, deployed service, or cross-owner files were changed. Issue #218 remains a separate H-owned fail-dark watcher fix; this work neither uses nor enables that watcher. No wiring handoff is required for this isolated prototype; a live adapter will require separate ownership review and design.

## Contract

`core.py` defines explicit owner arming, exactly two fixed tab identities, bounded count/rate and mandatory expiry; it emits only relay proposals for the other already-bound tab. It has no API for changing rules, making external actions, or spending. Input state ambiguity, unknown identities, login/permission/credential prompts, state changes, and message/rate caps pause. Content is never copied into in-memory records. Duplicate sends are single-claim; uncertain acknowledgments stop without retry; restart reconciliation is explicitly paused. `FakeTransport` is an inert local test double.

Review follow-up hardening binds dispatch to an exact in-memory proposal, validates expiry/stop/current-ready state at claim time, and routes only complete assistant messages with adapter-provided message IDs. Owner/user messages and own relay echoes are ignored; streaming output waits; equal text under distinct source IDs is preserved. No substring or semantic message classifier grants authority.

Long messages use ordered, uniquely batch-identified Unicode-codepoint portions; reassembly preserves every codepoint, newline and order. The fake transport models per-part sending if a fixture cap requires portions; a partial/uncertain result stops the batch and burns the proposal so no subsequent part or retry is sent. Where the complete draft fits the transport limit, the fixture uses one portion / one send. Live integration must prefer assembling and verifying the whole draft before one send where supported, and surface per-part reconciliation if forced to send multiple messages.

Contract coordination requested on Z's #222 PR: its `SendOutcome` uncertain state and no-retry behavior align with this core's burned proposal; the coordinator still needs a read contract exposing stable source message IDs, speaker (assistant vs owner), completeness/streaming state, and own-send/relay-echo identity. Current work remains fixture-only. No independent DOM/tab identity oracle, real send/readback, durable recovery, real browser, laptop stop binding, or unattended-run proof exists; this is not evidence Arena automation is possible or safe.
