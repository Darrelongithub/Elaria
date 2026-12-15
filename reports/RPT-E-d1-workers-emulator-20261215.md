# Agent E — local Workers/D1 emulator attempt

## Disposition: blocked, not a Python adapter integration pass

Synced `origin/main` at `d2e8728975ecf3c0a5e25366cf218fa138439ac2` (includes PR #212). In this sandbox the actual D1 adapter was **not exercised inside a Python Worker**. The owner reports an independent Python Worker emulator run that reached the adapter but failed duplicate classification; the cause and Python/JavaScript conversion are not yet verified. Do not treat the local fake or the separate JavaScript probe below as a pass for this requirement. No account, deployment, credentials, secrets, paid resources or real Cloudflare services were used. No application code was changed.

## Attempt and blocker

- Node `v22.22.3`, npm `10.9.8`, Python `3.11.2`; installed Wrangler `4.173.1` into a temporary directory using npm and `workers-py 1.17.10`/pytest into a temporary virtual environment. No dependency or deployment files were added to the repository.
- Created an isolated, temporary Python Worker project containing a **copy of the actual** `src/alive/d1_inbox.py` and a local-only D1 binding. Started `wrangler dev --local`; Wrangler reported the D1 binding was local and attached the adapter as a Python module, but `workerd` exited before the Worker could start. It attempted to fetch `pyodide_0.28.2_2025-01-16_22.capnp.bin` from `pyodide-capnp-bin.edgeworker.net` and failed TLS with `tls handshake eof`; that host is outside this sandbox's allowed outbound hosts. The Worker never handled a request.
- Also tried `pywrangler dev --help`: its environment setup tried to download Python 3.13 from a GitHub release and failed TLS/connection, even with system certificates enabled. This is an additional setup blocker, not evidence about D1 or the adapter.
- `ELARIA_LOCAL_WRANGLER=/tmp/elaria-cf-local/node_modules/.bin/wrangler PYTHONPATH=src /tmp/elaria-cf-venv/bin/python -m pytest -q tests/test_e_d1_workers_emulator.py` → **exit 1**, 1 failed because the Python Workers runtime did not start; the adapter assertions did not run. This opt-in test remains a failing test when enabled under this restriction, not a skip or simulated pass.

## Owner report and SDK setup follow-up

The owner independently ran the original pinned opt-in test on a laptop with Node 22.23.3 and npm 10.9.9. They reported that Pyodide downloaded and workerd loaded Python 3.13, but the Worker failed to import `workers` (`ModuleNotFoundError`); no adapter assertions ran. Installing `workers-py` in the parent Python/uv environment alone does not bundle the SDK into the temporary Worker. This is the owner's reported result, not a local reproduction.

The isolated harness now sets `compatibility_flags = ["python_workers", "disable_python_external_sdk"]` in its temporary Wrangler configuration. [workerd Python Workers documentation](https://workerd.dev/docs/services/workers/#python-workers) says that from compatibility date 2026-04-21 the SDK is no longer built in by default and this flag opts back into the built-in SDK. This dependency-free **local test** deliberately uses that compatibility mode. Alternatively, Cloudflare's [Python packages documentation](https://developers.cloudflare.com/workers/languages/python/packages/) specifies a Worker-local `pyproject.toml` and `pywrangler` to bundle packages; a separately validated production build should select and test its own SDK packaging rather than assume this test configuration matches it. Installing `workers-py` outside the Worker does not validate the external SDK mode.

The owner subsequently reported that the updated head `0f4f7c6` started the Python Worker with Wrangler 4.173.1 and reached the actual adapter, but failed `duplicate classification` (1 configuration test passed, 1 integration test failed). This provides independent evidence the SDK import was reached in that local environment, **not** a passing adapter test. It did not identify which field differed. Issue #217 tracks the unresolved failure.

After syncing `origin/main` at `501d366`, the fixture now records only fixture-created values and D1 batch `success`/`meta.changes` types and representations; it compares fresh acceptance and duplicate replay both before and after the intentional deferred-FK rollback, and explicitly tests a lost-response replay and both missing-outbox states. The tracer forwards actual D1 calls/results unchanged. Default-running tests use local doubles to check the fixture and failure diagnostics, not Cloudflare behavior. A new opt-in sandbox run still exited 1 (**4 passed, 1 failed**) before Python Worker startup due to the blocked Pyodide fetch; the adapter assertions were not reached here. The earlier diagnostic did not establish a root cause, so no adapter behavior was changed on speculation; the owner subsequently identified the harness race described below. Keep the PR draft and request the owner rerun the instrumented opt-in test and provide its fixture-only failure details (or pass result).

## Owner diagnostic and single-request harness correction

The owner reports a diagnostic run of `7030bb2`: **4 passed, 1 failed**, with `first.created=False`, `duplicate.created=False`, state `pending` and all batch changes zero. Wrangler logged one 200 response after 11.5 seconds followed by three 500 responses, while the test client used a two-second HTTP timeout and retried GET requests. Those logs support a concrete **harness race**: timed-out fixture requests may continue mutating the same local database as retried fixture requests run. The earlier 200 suggests, but does not prove, a successful single execution because its body was not captured. The result does not establish an adapter defect or pass.

The local harness now uses a side-effect-free `/health` endpoint for repeatable readiness checks. Only after capturing `200 READY` does it send **one** `/fixture` request, with a 120-second response timeout; it never retries the fixture after any connection or response error and labels an unavailable response as an **ambiguous outcome**. Local tests verify the health handler has no database access, a fixture taking 2.2 seconds executes once and returns, and a deliberately timed-out fixture also executes once without retry. These are loopback HTTP/harness regressions, not Cloudflare integration results. Fixture-only batch diagnostics remain available on a captured failure.

After the change the explicit opt-in run in this sandbox remains blocked at runtime startup: **exit 1, 7 passed, 1 failed** (Pyodide bundle TLS/egress failure); no Python Worker fixture response was captured. Request an independent owner rerun with the updated head. Keep this PR draft until one actual Python/D1 fixture response is captured and passes; if a read times out, treat it as ambiguous, not a success or reason to resend automatically.

## Reproducible opt-in test

`tests/test_e_d1_workers_emulator.py` builds a fresh temporary project, copies the actual adapter, and starts the specified Wrangler executable with `dev --local` and a loopback-only listener. The only database binding is local and uses a local placeholder name. Once `/health` returns READY, it sends exactly one fixture request and checks actual Python-to-D1 binding and result conversion by calling `initialize`, `accept`, `pending`, and `mark_delivered`; it also tests deferred-FK rollback, duplicate acceptance, original-byte preservation, and missing-outbox replay for pending and delivered rows. It fails on startup failure, a non-200 response or any failed assertion; it is skipped by default unless explicitly enabled. The fixture stops its child process and removes its temporary project. It does not create a remote resource or invoke `deploy`.

To rerun in a network-permitted development environment, install a compatible Wrangler locally (for example `npm install --prefix /tmp/elaria-cf-tools --no-audit --no-fund wrangler@4.173.1`), install pytest in an isolated Python environment, and run:

```sh
ELARIA_LOCAL_WRANGLER=/tmp/elaria-cf-tools/node_modules/.bin/wrangler \
  PYTHONPATH=src python -m pytest -q tests/test_e_d1_workers_emulator.py
```

A successful run requires local availability of the workerd-compatible Pyodide bundle; it establishes only emulator behavior, not real Cloudflare deployment, multi-isolate concurrency, production durability, network delivery or billing. Confirm use of local-only D1 and no remote bindings when configuring any future run.

## Separate local JavaScript/D1 probe — limited evidence

Using the same local Wrangler/workerd installation, a temporary **JavaScript** Worker and local D1 database started successfully. A minimal independent SQL probe enabled `PRAGMA defer_foreign_keys = ON`, inserted an outbox child before its parent in a batch and confirmed success; a second batch inserted an unresolved child and failed at commit, leaving only the valid row. It returned HTTP 200 with `{"ok":true,"results":[{"id":"one"}]}`. This is a positive local SQL/FK observation only: the JavaScript probe did **not** import or execute the Python adapter, did not test duplicate or missing-outbox adapter behavior, and cannot prove Python binding/result conversion. Wrangler warned that `Request.cf` metadata could not be fetched and used a placeholder; the local D1 probe nonetheless ran. Its server was stopped.


### Additional local JavaScript control after manager review

An isolated JS Worker with local D1 used the actual adapter SQL constants from this checkout and ran new/duplicate acceptance both before and after an intentionally failed deferred-FK batch. It observed `changes=[0,1,1,0]` then `[0,0,0,0]`, state `pending`, both before and after rollback; the invalid FK batch was rejected and its orphan absent. This is limited evidence that the JavaScript/local-D1 SQL path behaved as expected in this sequence; it does not execute the Python adapter or prove the owner failure is absent, nor isolate Python proxy conversion. The local server was stopped.

## Existing suites and ownership

`PYTHONPATH=src /tmp/elaria-cf-venv/bin/python -m pytest -q tests/test_e_alive_layer.py tests/test_e_alive_sync.py tests/test_e_whatsapp_cloud.py tests/test_e_whatsapp_transport.py tests/test_e_d1_inbox.py tests/test_e_cloudflare_storage_contract.py tests/test_e_d1_workers_emulator.py` → **130 passed, 1 skipped**, exit 0. The skipped test is exactly the opt-in emulator test; it is **not** counted as an emulator pass. Existing adapter tests use SQLite-shaped injected doubles, not real D1.

Only E-owned test/report paths are changed. Before production integration, obtain an environment that can load the Python Workers runtime, run the opt-in test without a skip, verify the actual Pyodide/D1 conversion and replay behavior, and independently review the resulting evidence. Queue/fencing, production Meta integration, deployment, and any non-E-owned packaging or configuration remain separate handoffs.
