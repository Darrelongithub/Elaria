> Combined-review note: the working tree additionally counts requests once an
> HTTP response is received, refuses replies without a confirmed stop marker,
> and declares the direct httpcore dependency. Real providers remain unverified.

# RPT-I — Provider boundary: exact text, time limits, empty answers, rate limits, concurrency

2026-12-22, lane I, based on `e6385ab`. For combined review, not merged.

No real provider was called and nothing was paid. Every provider in this report is a server on
127.0.0.1 or a function in a test.

## 1. What was wrong, and what happens now

| Topic | Before | Now |
|---|---|---|
| Text | Whitespace was collapsed and everything after 4,000 characters was dropped, with no sign of it. | The provider gets the exact text. If it is over 4,000 characters, not text, or not valid UTF-8, `material()` raises `PromptRefused` and sends nothing. |
| Time limit | 15 s for each wait, started again by every byte. A provider that kept sending could hold a call for ever, and the name lookup had no limit. | 15 s for each wait and 60 s for the whole request, name lookup included. The request is sent once. |
| Empty and unfinished answers | Counted as a success: empty text, text cut off by the output limit, and half an answer next to an error. | `ReplyRejected`, which gives the reason and the provider's `finish_reason`. The tokens used are still recorded. |
| Rate limits | `Retry-After` was read only as a number of seconds, and `material()` did not pause after a 429. | The pause that the provider asks for is kept: seconds, a date, or OpenRouter's reset time. It is at least 1 s and at most 24 h, and 5 minutes if none is given. A 429 inside a 200 and a 503 that names a pause count too. The pause outlasts midnight and restarts. |
| Reply size | The 1 MiB cap was checked after everything had been read. A 680 KB compressed reply took 700 MB of memory. | Reading stops at the cap. Compressed replies are not asked for and never unpacked. |
| Daily count | The daemon, its phone service and the CLI overwrote each other's count. With two routers at once, 186 of 200 rounds lost calls and 14 left an unreadable file, which stops the daemon from starting. | Each change locks the file and reads it first. 0 of 200 lost calls, 0 unreadable. |

The files are `src/assistant/provider_router.py` and `src/assistant/cost.py`. This covers HR-C-7 (#238)
and lane I's part of HR-C-8 (#241).

## 2. The intermittent concurrency test

`tests/test_i_provider_routing.py::test_concurrent_material_calls_do_not_overspend`

It found a real fault. `_require_provider_columns()` in `cost.py` ran a `PRAGMA` on the shared SQLite
connection without the store's lock. sqlite3 keeps one statement for each SQL text, so two threads
could step the same one and each see only some of the columns. A good call was then refused with
"provider ledger columns missing". That could happen to real calls as well.

| Python 3.14.11, one process for each run | Failed |
|---|---|
| `main` | 16 of 150 |
| this change | 0 of 150 |

It never failed on Python 3.11.2. CPython changed how it reuses statements in 3.12, which fits.

The check now takes the lock, and the old test is unchanged. A new test looks at the lock itself, so
without the fix it fails every time, on any Python version.

## 3. What callers will notice

- `PromptRefused` is new. `ReplyRejected` is new and is a kind of `AdapterFailure`. Both are
  `ProviderRoutingError`.
- While a pause runs, `material()` raises `RateLimited`. It used to be `ProviderUnavailable`.
- `material(..., reasoning_effort="low")` is new and off by default. No caller uses it yet.
- `finish_reason` is on `ProviderResult`, on `ReplyRejected` and in the envelope's `provenance`.
- A call stays on the daily count when the provider may have done the work: after a rejected reply,
  and after a timeout or a lost connection once sending had begun. Every failure used to be given back.
- `revoice_material()` returns a fixed notice if it cannot quote the material whole, or if the material
  could end its own quotation.
- A blank personality reply becomes a fixed notice.
- There is a new file, `provider-router-state.lock`, next to the quota file.

## 4. What was tested

`tests/test_i_provider_router.py` is new, with 156 tests. They run the real adapters, router, ledger,
quota file and `httpx` against a local server, one of them over TLS. No existing test was changed.

| | Python 3.11.2 | Python 3.14.11 |
|---|---|---|
| New tests | 156 passed | 156 passed |
| Full suite on `main` | 4,566 passed, 4 failed | 4,532 passed, 38 failed |
| Full suite with this change | 4,722 passed, the same 4 failed | 4,688 passed, the same 38 failed |
| The same, with #246, #247, #252, #253, #254 and #255 merged in | 4,822 passed, 3 failed | not run |

- The four are the two errand tests from #250, the journal test from #249 (fixed by #253) and the lost
  executable bit from #248.
- The other 34 on 3.14 come from the test machine: its Python was built without `_ctypes`. 26 of them
  say so. The other 8 are playback tests, probably for the same reason.
- I undid the change one piece at a time, 61 ways. The new tests caught 60. The last one makes no
  difference, because `httpx` already ignores proxy settings here.
- 200,000 random rate-limit headers and 300,000 random replies, on each Python: always a whole answer
  or one of the router's own errors.

**Gemini, the provider that is switched on today,** goes through `gemini_client.py`, which belongs to
lane A. I tested it with the real Google SDK against a local server and changed nothing. The text
arrives unchanged, also at 60,000 characters. Cut-off and empty answers count as complete, there is no
time limit on the plain call, and a requested pause is ignored. Details are in #256.

## 5. What is not verified

- **Real providers.** The field names for the reasoning effort and for switching off OpenRouter's
  prompt compression come from documentation. Cloudflare's does not name the effort field, so
  `reasoning_effort` is a guess there. Real 429 replies may look different from mine.
- **OpenRouter's reset time** is read from the HTTP headers. If it comes only inside the reply, the
  pause is the 5-minute default.
- **Other systems.** Python 3.12 and 3.13, the owner's own machine, and systems without `fcntl`, where
  the quota file has no lock.
- **The owner's `httpcore` version.** 1.0.x from `uv.lock` was used here. The router now imports it
  directly.

## 6. Open points

- The limit stays at 4,000 characters. Long errands now go to Gemini, where `main` sent Groq a
  fragment. Full organiser batches with readable text still cannot be sorted (#257). Raising
  `MAX_MATERIAL_CHARS` is one line, but the judge sizes its prompts from it.
- `rpm`, `tpm` and `tpd` in the config are not enforced. The router relies on the provider's 429.
- A pause covers one model. OpenRouter's daily limit covers all of its free models together.
- Groq's public page lists 10 requests a minute for `openai/gpt-oss-20b`; the config says 30. The
  owner's account page decides.
- `mode="mock"` only labels the ledger row. With a verified provider and its key set, `material()`
  still makes the call. This is not new.
- If the ledger cannot record an answer, the call fails and comes off the daily count, although the
  provider did the work. This is not new.
- Memory recall gives the chat model the first 200 characters of a document without saying so
  (`memory.py:462` and `511`). It looks intended, and I only read the code, so I did not file it.
- The two errand tests still fail. Their list of report keys is out of date, and #250 asks Z to confirm
  the new keys first. With the four keys added in a scratch copy, both pass.

## 7. Handoffs

| | Lane | Subject |
|---|---|---|
| #256 | A | Gemini: cut-off and empty answers, no time limit, ignored pauses |
| #257 | C | organiser batches too long for one call; low reasoning effort |
| #258 | P | SMS text flattened and cut at 2,000 characters |
| #259 | H | pointer question flattened and cut at 200 characters |
| #260 | REACH | page summary covers only the first 3,000 characters |
| #261 | Z | errand analysis leaves files out; `httpcore` as a dependency |
