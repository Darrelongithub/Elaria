# O lane — issue #226 / completion of #225

## Deliverable and ownership

Changes are limited to O-owned `src/assistant/hands/core.py`, O-owned
`src/assistant/hands/README.md`, O-owned `tests/test_o_*.py`, and this O report.
`origin/main` was synced before work (main was `530618b`, the merge of #221); Z's
#222 mock-only transport/report is now included in main. No Z/H-owned files,
browser extension, watcher, live browser/account, credentials, profile, live
messages, installation, or deployment were touched.

`OwnerScopedRelay` is the runnable deterministic coordinator seam. Its narrow
`ScopedRelayTransport` protocol specifies explicit `designate`, stable read
cursor, read metadata, exact-content send attempt and receipt, `status`, `stop`,
`recover_inflight`, and read-only reconcile operations. `start()` insists on
literal fixture `owner_armed is True`, an unbound session, two distinct targets,
exact matching immutable bindings, bounded expiry, and an empty in-flight
recovery list. It drains bounded pre-session history to establish cursors and
refuses to arm if it cannot prove complete/provenanced baseline rows. `poll_once`
reads both sources, only routes completed/verified assistant messages to the
other fixed binding, advances own/relay echoes as data, rechecks transport state
before dispatch, and accepts only a full matching confirmed receipt. `status()`
is content-free; `stop()` is session-wide. Counters, TTL, message size, page
count, rate, and send deadline are bounded by structured `RelayPolicy` fields.

The only “judgment” implemented is deterministic bidirectional relay under
those owner-set numeric/continuation limits. There is no semantic/model
judgment, free-form text policy interpreter, owner-seat authentication, actual
browser adapter, or independent proof of transport metadata. The literal Python
boolean is not owner authentication.

## Content and long messages

Text never changes rules or destination. Missing/malformed speaker ownership,
stable ID, complete state, echo marker, truncation status, or cursor ordering
fails closed. Incomplete source rows retain their cursor and wait; they are not
sent. A full message up to the Z mock's 2,000-codepoint portion size is sent as
one logical content. Overlong messages pause by default without truncation. The
owner can enable portions only by explicitly setting `allow_continuations=True`
and a nonempty continuation protocol ID. That configuration declares receiver
continuation semantics but cannot prove the receiving AI follows them; all
parts must be confirmed in order, and any uncertain batch stops without retry.
Exact Unicode and line breaks are preserved by the test fake.

## Z protocol coordination / handoff

The canonical public row schema requested by review is `node_id`,
stable `message_id`, `speaker`, `metadata_verified`, `identity_stable`,
`completion_state` (`complete`/`streaming`/`unknown`), consistent boolean
`complete`, `state`, `truncated`, and `relay_echo`. O now strictly validates
this schema; unknown completion/identity pauses and streaming waits without
advancing the source cursor. The current Z PR head has not yet normalized to
this schema (it still exposes `role`/`role_verified`), so combined integration
against that head fails closed rather than using a test-only adapter. The O
tests exercise actual Z `ScopedTabTransport` and Z fake pages when that module
is available, and use `FakePage.seed(..., complete_state=...)` from the current
Z fixture API. At current heads O `c5ec6c9` + Z
`5598591cb5afa20f1321431b64a03f263e2c9396`, the combined run fails six
canonical-schema cases because Z has not exposed `speaker`/`metadata_verified`.
The mismatch is recorded on PR #228. No Z-owned files are copied or modified.

Owner-directed decisions are intentionally constrained: immutable
`RelayPolicy` rules are bound to one designated source conversation and select
only `relay`, `hold`, or `stop`. Exact SHA-256 rules match only that exact body;
a digest-free `hold`/`stop` may apply conversation-wide, while a digest-free
`relay` is deliberately ignored to prevent broad forwarding. Peer text cannot
alter the rules or destination. Default is hold, so relay must be selected in
the owner's session setup. There is no semantic/LLM judgment, arbitrary destination,
external action, or spending path. If `require_semantic_judgment=True`, session
start explicitly refuses with an unavailable-component error before designating
tabs; the coordinator never pretends exact-match rules are semantic judgment.
These exact-match rules are not the owner's free-form judgment instructions.
Safe implementation still requires a separately reviewed judgment component;
a bounded, typed owner instruction format and authenticated owner-only setup;
explicitly scoped allowed actions/destinations/limits; untrusted peer-text
separation; fail-closed behavior for ambiguity or unavailable judgment; and
adversarial tests proving instructions cannot expand permissions or bypass Stop.
None of those judgment capabilities is currently implemented.

## Validation and limits

`tests/test_o_orchestrator.py` covers a faithful O-local protocol fake and
calls the actual Z transport with its current fake fixture API. O-only
coordinator/orchestration/hands targets passed **318** after the canonical
schema change. At current heads O `3d60732f79902b3590f8c59945a76143557e089d` + Z `5598591cb5afa20f1321431b64a03f263e2c9396`, the exact O orchestrator integration run is **6 failed, 28 passed**; the broader O target run is **6 failed, 312 passed**. The six combined transport cases fail closed on Z's noncanonical `role`/`role_verified` rows. Z standalone transport tests passed **69** with one no-Chrome skip; the current Z browser-link suite at `5598591` passed **32**. Ownership lint/guard passed, guard self-test **11**. After Z normalizes and publishes its canonical schema, rerun the exact combined suite; there is not yet a green final cross-lane run.
The no-Chrome laptop pilot was not run. No claim of real Arena behavior, owner
seat authentication, semantic model judgment, real send/readback, or
simultaneous owner laptop use follows from these tests.
