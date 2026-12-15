"""Opt-in local Python Workers + D1 integration test of the actual adapter.

Set ELARIA_LOCAL_WRANGLER to an absolute path to a local Wrangler executable.
This invokes ONLY `wrangler dev --local`, uses an isolated temporary project and
local D1, and never configures a Cloudflare account or a remote resource.
It may need the Python Workers Pyodide runtime bundle downloaded by workerd.
"""
import http.client
import os
import signal
import shutil
import socket
import subprocess
import tempfile
import time
import tomllib
from pathlib import Path

import pytest


WORKER = '''from workers import Response, WorkerEntrypoint
from d1_inbox import D1InboxOutbox, D1StorageError
import traceback

class Default(WorkerEntrypoint):
    async def fetch(self, request):
        try:
            db = self.env.DB
            adapter = D1InboxOutbox(db)
            await adapter.initialize()
            # This is an ephemeral, local-only database in a temporary directory.
            await db.prepare('DELETE FROM alive_d1_outbox').run()
            await db.prepare('DELETE FROM alive_d1_inbox').run()
            # Verify transaction-local FK deferral and rollback on commit failure.
            rejected = False
            try:
                await db.batch([
                    db.prepare('PRAGMA defer_foreign_keys = ON'),
                    db.prepare("INSERT INTO alive_d1_outbox(message_id, envelope_b64, state) VALUES('orphan','eA==','pending')"),
                ])
            except Exception:
                rejected = True
            if not rejected or await adapter.pending():
                raise AssertionError('deferred foreign key failure did not roll back')
            fp = 'a' * 64
            first = await adapter.accept('message', fp, b'original', '2026-12-15T00:00:00Z')
            duplicate = await adapter.accept('message', fp, b'regenerated', '2026-12-15T00:00:00Z')
            if not first.created or duplicate.created or duplicate.outbox_state != 'pending':
                raise AssertionError('duplicate classification')
            pending = await adapter.pending()
            if len(pending) != 1 or pending[0].envelope != b'original':
                raise AssertionError('payload/result conversion')
            for mid, delivered in [('message', True), ('pending', False)]:
                if not delivered:
                    await adapter.accept(mid, fp, b'second', '2026-12-15T00:00:00Z')
                elif not await adapter.mark_delivered(mid):
                    raise AssertionError('delivery state update')
                await db.prepare('DELETE FROM alive_d1_outbox WHERE message_id=?').bind(mid).run()
                try:
                    await adapter.accept(mid, fp, b'regenerated', '2026-12-15T00:00:00Z')
                except D1StorageError:
                    pass
                else:
                    raise AssertionError('missing outbox unexpectedly accepted')
            if await adapter.pending():
                raise AssertionError('missing outbox recreated work')
            return Response('PASS')
        except Exception:
            return Response(traceback.format_exc(), status=500)
'''


# The flag selects the built-in Python Workers SDK for this dependency-free
# local test only; it does not validate a vendored production SDK bundle.
LOCAL_CONFIG = '''name = "local-elaria-adapter-test"
main = "src/worker.py"
compatibility_date = "2026-09-01"
compatibility_flags = ["python_workers", "disable_python_external_sdk"]
[[d1_databases]]
binding = "DB"
database_name = "local-elaria-adapter-test"
database_id = "local-elaria-adapter-test"
preview_database_id = "local-elaria-adapter-test"
'''


def test_local_worker_configuration_uses_builtin_sdk_and_local_binding():
    config = tomllib.loads(LOCAL_CONFIG)
    assert config['compatibility_flags'] == ['python_workers', 'disable_python_external_sdk']
    assert config['d1_databases'][0]['binding'] == 'DB'
    assert config['d1_databases'][0]['preview_database_id'] == 'local-elaria-adapter-test'
    assert 'remote' not in config['d1_databases'][0]
    assert 'account_id' not in config


@pytest.mark.skipif(not os.environ.get('ELARIA_LOCAL_WRANGLER'),
                    reason='opt-in local Workers/D1 emulator; set ELARIA_LOCAL_WRANGLER')
def test_actual_python_adapter_on_local_workers_d1():
    wrangler = Path(os.environ['ELARIA_LOCAL_WRANGLER']).resolve()
    assert wrangler.is_file(), 'ELARIA_LOCAL_WRANGLER must name an installed Wrangler executable'
    with tempfile.TemporaryDirectory(prefix='elaria-workers-d1-') as temporary:
        root = Path(temporary)
        src = root / 'src'
        src.mkdir()
        shutil.copyfile(Path(__file__).resolve().parents[1] / 'src/alive/d1_inbox.py',
                        src / 'd1_inbox.py')
        (src / 'worker.py').write_text(WORKER)
        (root / 'wrangler.toml').write_text(LOCAL_CONFIG)
        # Obtain a loopback-only port. There is an unavoidable small bind race;
        # the child failure is reported, never treated as a passing result.
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        env = dict(os.environ, CLOUDFLARE_SEND_METRICS='false')
        log_path = root / 'wrangler.log'
        with log_path.open('w+') as log:
            process = subprocess.Popen(
                [str(wrangler), 'dev', '--local', '--ip', '127.0.0.1', '--port', str(port),
                 '--config', str(root / 'wrangler.toml')],
                cwd=root, stdout=log, stderr=subprocess.STDOUT, env=env,
                start_new_session=True,
            )
            try:
                deadline = time.monotonic() + 60
                response = None
                while time.monotonic() < deadline and process.poll() is None:
                    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
                    try:
                        conn.request('GET', '/')
                        reply = conn.getresponse()
                        response = (reply.status, reply.read().decode('utf-8', 'replace'))
                        break
                    except OSError:
                        time.sleep(0.25)
                    finally:
                        conn.close()
                log.flush()
                log.seek(0)
                details = log.read()[-12000:]
                assert response is not None, f'Local Python Workers runtime did not start:\n{details}'
                assert response == (200, 'PASS'), f'Local adapter test failed: {response!r}\n{details}'
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=5)
