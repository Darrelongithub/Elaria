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

The combined review identified Z's actual row schema:
`node_id`, `message_id`, `speaker`, `metadata_verified`, `identity_stable`,
`complete`, `relay_echo`, `state`, and `truncated`. O now consumes these exact
names (not the earlier `role`/`role_verified` proposal). Missing or unknown
metadata pauses; incomplete/streaming rows wait without advancing the source
cursor. The O tests exercise actual Z `ScopedTabTransport` with Z fake pages
when that module is available, and keep the O-local protocol fake for isolated
runs. Cross-lane run used exact unmerged Z PR #228 head `bb68be8` in a temporary
source overlay (`ELARIA_Z_LINK_SOURCE`); combined
`tests/test_o_orchestrator.py` passed 34/34. The committed test uses the normal
package path once Z is merged and skips only combined tests while that Z-owned
package is absent. No Z-owned files are copied or modified.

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

## Validation and limits

`tests/test_o_orchestrator.py` covers a faithful O-local protocol fake and, when
the Z package is available, the actual Z `ScopedTabTransport` + Z fake pages.
Combined tests against PR #228 head `bb68be8` passed **34/34** via the temporary
source overlay. The complete O coordinator/orchestration/hands target run
passed **318**. Z's own transport suite passed **69**, with one honest no-Chrome
pilot skip; the PR #228 browser-link suite passed **14**. Ownership lint and the
trusted O guard passed; guard self-test passed **11**. These tests cover
multi-turn routing, owner relay/hold/stop rules, source identity/role/completion,
streaming, exact Unicode/newline fidelity, caps, stop/state/expiry,
bad/truncated data, uncertain/partial sends, restart and content-free records.
The no-Chrome laptop pilot was not run. No claim of real Arena behavior, owner
seat authentication, semantic model judgment, real send/readback, or
simultaneous owner laptop use follows from these tests.
