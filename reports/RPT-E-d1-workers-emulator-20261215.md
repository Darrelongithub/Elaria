# Agent E — local Workers/D1 emulator attempt

## Disposition: blocked, not a Python adapter integration pass

Synced `origin/main` at `d2e8728975ecf3c0a5e25366cf218fa138439ac2` (includes PR #212). The actual D1 adapter was **not exercised inside a Python Worker** and Python/JavaScript binding/result conversion remains **untested**. Do not treat the local fake or the separate JavaScript probe below as a pass for this requirement. No account, deployment, credentials, secrets, paid resources or real Cloudflare services were used. No application code was changed.

## Attempt and blocker

- Node `v22.22.3`, npm `10.9.8`, Python `3.11.2`; installed Wrangler `4.173.1` into a temporary directory using npm and `workers-py 1.17.10`/pytest into a temporary virtual environment. No dependency or deployment files were added to the repository.
- Created an isolated, temporary Python Worker project containing a **copy of the actual** `src/alive/d1_inbox.py` and a local-only D1 binding. Started `wrangler dev --local`; Wrangler reported the D1 binding was local and attached the adapter as a Python module, but `workerd` exited before the Worker could start. It attempted to fetch `pyodide_0.28.2_2025-01-16_22.capnp.bin` from `pyodide-capnp-bin.edgeworker.net` and failed TLS with `tls handshake eof`; that host is outside this sandbox's allowed outbound hosts. The Worker never handled a request.
- Also tried `pywrangler dev --help`: its environment setup tried to download Python 3.13 from a GitHub release and failed TLS/connection, even with system certificates enabled. This is an additional setup blocker, not evidence about D1 or the adapter.
- `ELARIA_LOCAL_WRANGLER=/tmp/elaria-cf-local/node_modules/.bin/wrangler PYTHONPATH=src /tmp/elaria-cf-venv/bin/python -m pytest -q tests/test_e_d1_workers_emulator.py` → **exit 1**, 1 failed because the Python Workers runtime did not start; the adapter assertions did not run. This opt-in test remains a failing test when enabled under this restriction, not a skip or simulated pass.

## Owner report and SDK setup follow-up

The owner independently ran the original pinned opt-in test on a laptop with Node 22.23.3 and npm 10.9.9. They reported that Pyodide downloaded and workerd loaded Python 3.13, but the Worker failed to import `workers` (`ModuleNotFoundError`); no adapter assertions ran. Installing `workers-py` in the parent Python/uv environment alone does not bundle the SDK into the temporary Worker. This is the owner's reported result, not a local reproduction.

The isolated harness now sets `compatibility_flags = ["python_workers", "disable_python_external_sdk"]` in its temporary Wrangler configuration. [workerd Python Workers documentation](https://workerd.dev/docs/services/workers/#python-workers) says that from compatibility date 2026-04-21 the SDK is no longer built in by default and this flag opts back into the built-in SDK. This dependency-free **local test** deliberately uses that compatibility mode. Alternatively, Cloudflare's [Python packages documentation](https://developers.cloudflare.com/workers/languages/python/packages/) specifies a Worker-local `pyproject.toml` and `pywrangler` to bundle packages; a separately validated production build should select and test its own SDK packaging rather than assume this test configuration matches it. Installing `workers-py` outside the Worker does not validate the external SDK mode.

The updated flag is documented but **has not been verified to resolve the import on a running Python Worker**. A new explicit opt-in sandbox run still failed before Worker startup when workerd could not fetch the Pyodide bundle: exit 1, **1 failed and 1 configuration test passed**. The adapter and SDK import were not reached. A default-running configuration test checks the generated local config and flag without claiming runtime behavior. Keep this PR draft until an independent opt-in run with Pyodide available actually executes and passes the adapter assertions; report any further failure honestly.

## Reproducible opt-in test

`tests/test_e_d1_workers_emulator.py` builds a fresh temporary project, copies the actual adapter, and starts the specified Wrangler executable with `dev --local` and a loopback-only listener. The only database binding is local and uses a local placeholder name. When the runtime starts, it checks actual Python-to-D1 binding and result conversion by calling `initialize`, `accept`, `pending`, and `mark_delivered`; it also tests deferred-FK rollback, duplicate acceptance, original-byte preservation, and missing-outbox replay for pending and delivered rows. It fails on startup failure, a non-200 response or any failed assertion; it is skipped by default unless explicitly enabled. The fixture stops its child process and removes its temporary project. It does not create a remote resource or invoke `deploy`.

To rerun in a network-permitted development environment, install a compatible Wrangler locally (for example `npm install --prefix /tmp/elaria-cf-tools --no-audit --no-fund wrangler@4.173.1`), install pytest in an isolated Python environment, and run:

```sh
ELARIA_LOCAL_WRANGLER=/tmp/elaria-cf-tools/node_modules/.bin/wrangler \
  PYTHONPATH=src python -m pytest -q tests/test_e_d1_workers_emulator.py
```

A successful run requires local availability of the workerd-compatible Pyodide bundle; it establishes only emulator behavior, not real Cloudflare deployment, multi-isolate concurrency, production durability, network delivery or billing. Confirm use of local-only D1 and no remote bindings when configuring any future run.

## Separate local JavaScript/D1 probe — limited evidence

Using the same local Wrangler/workerd installation, a temporary **JavaScript** Worker and local D1 database started successfully. A minimal independent SQL probe enabled `PRAGMA defer_foreign_keys = ON`, inserted an outbox child before its parent in a batch and confirmed success; a second batch inserted an unresolved child and failed at commit, leaving only the valid row. It returned HTTP 200 with `{"ok":true,"results":[{"id":"one"}]}`. This is a positive local SQL/FK observation only: the JavaScript probe did **not** import or execute the Python adapter, did not test duplicate or missing-outbox adapter behavior, and cannot prove Python binding/result conversion. Wrangler warned that `Request.cf` metadata could not be fetched and used a placeholder; the local D1 probe nonetheless ran. Its server was stopped.

## Existing suites and ownership

`PYTHONPATH=src /tmp/elaria-cf-venv/bin/python -m pytest -q tests/test_e_alive_layer.py tests/test_e_alive_sync.py tests/test_e_whatsapp_cloud.py tests/test_e_whatsapp_transport.py tests/test_e_d1_inbox.py tests/test_e_cloudflare_storage_contract.py tests/test_e_d1_workers_emulator.py` → **124 passed, 1 skipped**, exit 0. The skipped test is exactly the opt-in emulator test; it is **not** counted as an emulator pass. Existing adapter tests use SQLite-shaped injected doubles, not real D1.

Only E-owned test/report paths are changed. Before production integration, obtain an environment that can load the Python Workers runtime, run the opt-in test without a skip, verify the actual Pyodide/D1 conversion and replay behavior, and independently review the resulting evidence. Queue/fencing, production Meta integration, deployment, and any non-E-owned packaging or configuration remain separate handoffs.
