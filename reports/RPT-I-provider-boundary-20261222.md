# RPT-I — Provider boundary: exact text, time limits, empty answers, rate limits, concurrency

Lane I, 2026-12-22, updated 2026-12-23. The work is in `main` since #263, with stricter rules from the
combined review. #262 now holds only what was still wrong after that (section 2). For combined review,
not merged.

No real provider was called and nothing was paid. Every provider in this report is a server on
127.0.0.1 or a function in a test.

## 1. What was wrong on `e6385ab`, and what happens now

| Topic | Before | Now |
|---|---|---|
| Text | Whitespace was collapsed and everything after 4,000 characters was dropped, with no sign of it. | The provider gets the exact text. If it is over 4,000 characters, not text, or not valid UTF-8, `material()` raises `PromptRefused` and sends nothing. |
| Time limit | 15 s for each wait, started again by every byte. A provider that kept sending could hold a call for ever, and the name lookup had no limit. | 15 s for each wait and 60 s for the whole request, name lookup included. The request is sent once. |
| Empty and unfinished answers | Counted as a success: empty text, text cut off by the output limit, and half an answer next to an error. | Only an answer that the provider marks as finished (`finish_reason: "stop"`) is accepted. Anything else raises `ReplyRejected` with the reason. The tokens used are still recorded. |
| Rate limits | `Retry-After` was read only as a number of seconds, and `material()` did not pause after a 429. | The pause that the provider asks for is kept: seconds, a date, or OpenRouter's reset time. It is at least 1 s and at most 24 h, and 5 minutes if none is given. A 429 inside a 200 and a 503 that names a pause count too. The pause outlasts midnight and restarts. |
| Reply size | The 1 MiB cap was checked after everything had been read. A 680 KB compressed reply took 700 MB of memory. | Reading stops at the cap. Compressed answers are not asked for and never unpacked. |
| What counts | A failed call was always taken off the daily count again. | A call counts as soon as any of it may have been sent, whatever comes back. |
| Quota file | The daemon, its phone service and the CLI overwrote each other's count. In a stress test with two routers, 197 of 200 rounds lost calls and 3 left an unreadable file, which stops the daemon from starting. The file was also read and written through symbolic links. | Each change locks the file and reads it first: in the same test, 0 of 200 rounds lost a call or left a broken file. Links are refused, and every save has its own temporary file. |

The files are `src/assistant/provider_router.py` and `src/assistant/cost.py`. This covers HR-C-7 (#238)
and lane I's part of HR-C-8 (#241).

## 2. What was still wrong in `main` after #263

| When | What happened | Now |
|---|---|---|
| The ledger fails after a call was sent, for example because the disk is full | The call came off the daily count. The mark that it counts was on the first error, and the ledger's own error replaced that one. | The mark is on the request, so no later error can lose it. |
| The ledger fails while it records a 429 | The pause was lost as well, and the next call went out at once. | The pause is saved before the ledger is written. |
| The body of a 429 is compressed, or trickles in without an end | No pause. The call failed as a connection error, in the second case only after 60 s. | Only the body of a 200 is read. |
| Gemini's adapter answers as another model | The answer was refused, but the call came off the count. | It stays on the count. |

I found all four by reading and testing the code, not in real use.

## 3. The intermittent concurrency test

`tests/test_i_provider_routing.py::test_concurrent_material_calls_do_not_overspend`

It found a real fault. `_require_provider_columns()` in `cost.py` ran a `PRAGMA` on the shared SQLite
connection without the store's lock. sqlite3 keeps one statement for each SQL text, so two threads
could step the same one and each see only some of the columns. A good call was then refused with
"provider ledger columns missing". That could happen to real calls as well.

| Python 3.14.11 | `e6385ab` | this change |
|---|---|---|
| the test, 150 runs, one after the other | 14 failed | 0 failed |
| two threads doing only this check, 200 rounds | 169 refused a good ledger | 0 |

The test alone proves little, because a busy machine hides the fault. With three runs at a time, the
old code passed all 150 too. It never failed on Python 3.11.2. CPython changed how it reuses
statements in 3.12, which fits.

The check now takes the lock, and the old test is unchanged. A new test looks at the lock itself, so
without the fix it fails every time, on any Python version.

## 4. What callers will notice

- `PromptRefused` is new. `ReplyRejected` is new and is a kind of `AdapterFailure`. Both are
  `ProviderRoutingError`.
- An answer whose `finish_reason` is missing or is not `"stop"` is refused. Groq's client library
  requires the field. OpenRouter allows it to be empty, and Cloudflare's schema for this model does not
  mention it, so whole answers could be refused there.
- While a pause runs, `material()` raises `RateLimited`. It used to be `ProviderUnavailable`.
- `material(..., reasoning_effort="low")` is new and off by default. Pass it only for a model that has
  the setting: a provider may refuse it for others, and such a call counts.
- `finish_reason` is on `ProviderResult`, on `ReplyRejected` and in the envelope's `provenance`.
- A failed call comes off the daily count only if nothing was sent, for example because there was no
  connection. HTTP errors and 429s stay on it, and for Cloudflare so do the neurons reserved for the
  call. **So a wrong key or a failing provider uses up the day's cap.** After that `material()` only says
  that the bucket is exhausted, and the real reason is in the ledger's `error` column. An adapter
  reports sending with `req.sent.set()`.
- `revoice_material()` returns a fixed notice if it cannot quote the material whole, or if the material
  could end its own quotation.
- A blank personality reply becomes a fixed notice. After a slow refusal, the step down to flash-lite
  no longer fails with "clock moved backwards".
- There is a new file, `provider-router-state.lock`, next to the quota file. No call is made if either
  of them is a symbolic link, or if the system has no `fcntl` file locks. If the quota file is a link
  or cannot be read, the daemon does not start. A data folder behind a link works.

## 5. What was tested

`tests/test_i_provider_router.py` has 201 cases, 39 more than on `main`. They run the real adapters,
router, ledger, quota file and `httpx` against a local server, two of them over TLS. Those two need the
`cryptography` package, which the project does not install, and are skipped without it. No existing test
was removed or loosened.

| | Python 3.11.2 | Python 3.14.11 |
|---|---|---|
| `tests/test_i_provider_router.py` | 201 passed | 201 passed |
| Full suite on `main` (`28e2580`) | 4,903 passed | 4,903 passed |
| Full suite with this change | 4,942 passed | 4,942 passed |

No test failed. The run with this change was on a clean clone of commit `ecf5d33`. Each full run
skipped eight tests, none of them about providers: three need a Workers emulator, a real cloud voice or
Chrome, and five are cases that do not apply. One slow test is left out by the project's settings.

- With `main`'s router, twelve of the tests fail. Eight of them show the four faults in section 2. The
  other four fail only because the constructor of an internal class changed.
- I undid the router one part at a time, 121 ways, and ran lane I's tests each time. 118 were caught by
  this file and 2 by older tests. The one that nothing catches is the `fsync` before a save, which
  only matters in a power cut.
- On each Python version, 300,000 altered replies gave only finished answers, `ReplyRejected` or
  `RateLimited`, and 200,000 altered headers gave only pauses between 1 s and 24 h.
- The test file also passes on `httpx` 0.27.0, the oldest version that the project allows.

**Gemini, the provider that is switched on today,** goes through `gemini_client.py`, which belongs to
lane A. I tested it with the real Google SDK against a local server and changed nothing. The text
arrives unchanged, also at 60,000 characters. Cut-off and empty answers count as complete, there is no
time limit on the plain call, and a requested pause is ignored. Details are in #256.

## 6. What is not verified

- **Real providers.** The field names for the reasoning effort and for switching off OpenRouter's
  prompt compression come from documentation. Cloudflare's does not name the effort field, so
  `reasoning_effort` is a guess there. Real 429 replies may look different from mine. If a provider
  compresses its answer although we ask it not to, the answer is refused.
- **Which failed calls a provider counts.** OpenRouter says that it counts them, although one outside
  test found that it did not. I found nothing from Groq or Cloudflare. If they do not, our count is
  higher than theirs.
- **OpenRouter's reset time** is read from the HTTP headers. If it comes only inside the reply, the
  pause is the 5-minute default.
- **A slow upload** was tested with a stand-in for the connection, not with a real one.
- **Other systems.** Python 3.12 and 3.13, and the owner's own machine.

## 7. Open points

- **Long errands stay with Gemini.** One call still carries at most 4,000 characters, so a longer errand
  makes its one Gemini call, where `e6385ab` sent Groq a fragment. Z asked in #262 whether to split such
  prompts for Groq. Lane I advises against it for now. `errand.py` keeps Groq's answers out of the report
  on purpose, and a test checks that, so more Groq calls would add nothing. A step may also make only two
  calls and keeps one for Gemini, while a full prompt of 24,000 characters would need at least six.
- **For the owner to decide:** with Groq on, the report of a short errand therefore has only what the
  local analysis found, and a longer one also has Gemini's findings. The owner's rule was Groq first for
  all material. If Groq's findings should reach the report, Gemini has to re-voice them first, and
  splitting long errands would then make sense.
- Full organiser batches with readable text still cannot be sorted (#257). Raising
  `MAX_MATERIAL_CHARS` is one line, but the judge sizes its prompts from it.
- `rpm`, `tpm` and `tpd` in the config are not enforced. The router relies on the provider's 429.
- A pause covers one model. OpenRouter's daily limit covers all of its free models together.
- Groq's public page lists 10 requests a minute for `openai/gpt-oss-20b`; the config says 30. The
  owner's account page decides.
- Our count starts again at midnight UTC. Cloudflare may count the last 24 hours instead: a change to
  its documentation says so but is not published yet (cloudflare/cloudflare-docs#36628).
- `mode="mock"` only labels the ledger row. With a verified provider and its key set, `material()`
  still makes the call. This is not new.
- A process that is killed in the middle of a save leaves its temporary file behind, a few hundred
  bytes that only the owner can read.
- Memory recall gives the chat model the first 200 characters of a document or transcript without
  saying so (`memory.py:462` and `511`). It looks intended, and I only read the code, so I did not file
  it.

## 8. Handoffs

| | Lane | Subject | State |
|---|---|---|---|
| #256 | A | Gemini: cut-off and empty answers, no time limit, ignored pauses | open |
| #257 | C | organiser batches too long for one call; low reasoning effort | open |
| #258 | P | SMS text flattened and cut at 2,000 characters | open |
| #259 | H | pointer question flattened and cut at 200 characters | open |
| #260 | REACH | page summary covers only the first 3,000 characters | open |
| #261 | Z | errand analysis leaves files out; `httpcore` as a dependency | `httpcore` is in `main`. Z has done items 1 and 3 on its own branch, which is not on GitHub. For item 2, see section 7 |

#250 is settled: Z confirmed the 20 report keys, and `main`'s test lists them.
