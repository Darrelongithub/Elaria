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

The O protocol is implemented without blocking on Z. It is aligned with #222's
session `designate/read/send/status/stop/recover_inflight` concepts and send
outcome states. The current merged #222 `ReadOutcome` rows expose `node_id`,
`role`, `text`, and `truncated`, but not O's required explicit
`role_verified`, `identity_stable`, `complete`, or `relay_echo` flags (nor a
readiness snapshot per row). The orchestrator therefore rejects the current
mock row shape at bootstrap or poll rather than infer semantics. This is a
specific Z #223 integration handoff: enrich read rows/outcome with trusted role
and stable message identity, completion/streaming and echo provenance, and fresh
state; then run shared contract tests. The local O fake demonstrates the
required contract, not real DOM or browser behavior.

## Validation and limits

`tests/test_o_orchestrator.py` is a faithful in-memory protocol fake for
multi-turn routing, baseline isolation, source identity/role/completion,
streaming, Unicode/newlines, caps, stop/state/expiry, bad/truncated data,
uncertain/partial sends, recovery, and no-content records. It also imports the
Z-owned #222 fake as a contract test and verifies the current read schema is
refused before any click because required metadata is absent. Validation after
sync: 311 O/coordinator/hands tests passed; the Z transport suite passed 69
with one honest no-Chrome pilot skip; ownership lint reported zero ownership
errors and the O guard self-test passed 11. No Chrome/real Arena integration
or laptop pilot ran. No claim of owner authentication, live AI judgment,
successful real send/readback, or simultaneous owner laptop use follows from
these tests.
