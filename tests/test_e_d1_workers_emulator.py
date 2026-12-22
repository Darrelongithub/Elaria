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
import json
import traceback
from urllib.parse import urlsplit


def value_info(value):
    # Only called for local fixture status/counters and D1 metadata, never rows.
    return {'type': type(value).__name__, 'repr': repr(value)[:80]}


class TracedBinding:
    """Forward real D1 calls unchanged; capture only fixture batch metadata."""
    def __init__(self, db, events):
        self.db, self.events, self.lose_next = db, events, False

    def prepare(self, sql):
        return self.db.prepare(sql)

    async def batch(self, statements):
        result = await self.db.batch(statements)
        # Diagnostics must not alter D1 results or turn a success into failure.
        try:
            def field(obj, name):
                return obj[name] if isinstance(obj, dict) else getattr(obj, name)
            metadata = []
            for item in result:
                metadata.append({'success': value_info(field(item, 'success')),
                                 'changes': value_info(field(field(item, 'meta'), 'changes'))})
            self.events.append({'batch_length': len(result), 'metadata': metadata})
        except Exception as exc:
            self.events.append({'diagnostic_error_type': type(exc).__name__})
        if self.lose_next:
            self.lose_next = False
            raise TimeoutError('simulated lost response after commit')
        return result


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        path = urlsplit(request.url).path
        if path == '/health':
            return Response('READY')
        if path != '/fixture':
            return Response('NOT FOUND', status=404)
        events = []
        try:
            db = self.env.DB
            traced = TracedBinding(db, events)
            adapter = D1InboxOutbox(traced)
            await adapter.initialize()
            # This is an ephemeral, local-only database in a temporary directory.
            await db.prepare('DELETE FROM alive_d1_outbox').run()
            await db.prepare('DELETE FROM alive_d1_inbox').run()
            fp = 'a' * 64

            async def check_duplicate(mid, phase):
                first = await adapter.accept(mid, fp, b'original', '2026-12-15T00:00:00Z')
                duplicate = await adapter.accept(mid, fp, b'regenerated', '2026-12-15T00:00:00Z')
                events.append({'phase': phase, 'first_created': value_info(first.created),
                               'duplicate_created': value_info(duplicate.created),
                               'duplicate_state': value_info(duplicate.outbox_state)})
                if first.created is not True or duplicate.created is not False or duplicate.outbox_state != 'pending':
                    raise AssertionError('duplicate classification: ' + phase)
                pending = await adapter.pending()
                if not any(x.message_id == mid and x.envelope == b'original' for x in pending):
                    raise AssertionError('fixture payload/result conversion: ' + phase)

            # Control with the same SQL but no preceding intentionally failed batch.
            await check_duplicate('control', 'before_forced_rollback')
            rejected = False
            try:
                await db.batch([
                    db.prepare('PRAGMA defer_foreign_keys = ON'),
                    db.prepare("INSERT INTO alive_d1_outbox(message_id, envelope_b64, state) VALUES('orphan','eA==','pending')"),
                ])
            except Exception:
                rejected = True
            events.append({'phase': 'forced_rollback', 'rejected': rejected})
            if not rejected or any(x.message_id == 'orphan' for x in await adapter.pending()):
                raise AssertionError('deferred foreign key failure did not roll back')
            await check_duplicate('message', 'after_forced_rollback')

            # The database commits, but the binding response is deliberately lost.
            traced.lose_next = True
            try:
                await adapter.accept('ambiguous', fp, b'committed', '2026-12-15T00:00:00Z')
            except D1StorageError:
                pass
            else:
                raise AssertionError('ambiguous response unexpectedly accepted')
            retry = await adapter.accept('ambiguous', fp, b'regenerated', '2026-12-15T00:00:00Z')
            events.append({'phase': 'ambiguous_retry', 'created': value_info(retry.created),
                           'state': value_info(retry.outbox_state)})
            if retry.created is not False or retry.outbox_state != 'pending':
                raise AssertionError('ambiguous retry classification')

            # Remove control and ambiguous fixtures so pending() checks are unambiguous.
            await db.prepare("DELETE FROM alive_d1_outbox WHERE message_id IN ('control','ambiguous')").run()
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
            return Response(json.dumps({'traceback': traceback.format_exc(), 'events': events}), status=500)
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


@pytest.mark.parametrize('proxy', [False, True], ids=['mapping-double', 'proxy-double'])
def test_instrumented_worker_runs_with_local_double(monkeypatch, proxy):
    # Harness regression only: this is NOT a Workers/D1 integration test.
    import asyncio
    import importlib.util
    import sys
    from types import ModuleType
    from alive import d1_inbox

    spec = importlib.util.spec_from_file_location(
        'e_d1_double_for_worker', Path(__file__).with_name('test_e_d1_inbox.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db = module.D1Double(proxy=proxy)
    workers = ModuleType('workers')

    class Response:
        def __init__(self, body, status=200):
            self.body, self.status = body, status

    class WorkerEntrypoint:
        pass

    workers.Response = Response
    workers.WorkerEntrypoint = WorkerEntrypoint
    monkeypatch.setitem(sys.modules, 'workers', workers)
    monkeypatch.setitem(sys.modules, 'd1_inbox', d1_inbox)
    namespace = {}
    exec(compile(WORKER, 'fixture_worker.py', 'exec'), namespace)
    worker = namespace['Default']()
    worker.env = type('Env', (), {'DB': db})()
    try:
        response = asyncio.run(worker.fetch(type('Request', (), {'url': 'http://localhost/fixture'})()))
        assert (response.status, response.body) == (200, 'PASS')
    finally:
        db.db.close()


def wait_for_health(port, process, *, timeout=90, request_timeout=2):
    """Only readiness requests are retried; /health has no DB side effects."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and process.poll() is None:
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=request_timeout)
        try:
            conn.request('GET', '/health')
            reply = conn.getresponse()
            status, body = reply.status, reply.read().decode('utf-8', 'replace')
            if (status, body) != (200, 'READY'):
                raise RuntimeError(f'Unexpected readiness response: {(status, body)!r}')
            return
        except (OSError, http.client.HTTPException):
            time.sleep(0.25)
        finally:
            conn.close()
    raise RuntimeError('Local Python Workers runtime did not become healthy')


def request_fixture_once(port, *, timeout=120):
    """Issue exactly one fixture request. Any transport failure is ambiguous."""
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
    try:
        conn.request('GET', '/fixture')
        reply = conn.getresponse()
        return reply.status, reply.read().decode('utf-8', 'replace')
    except (OSError, http.client.HTTPException) as exc:
        raise RuntimeError('Fixture response unavailable; outcome is ambiguous; not retried') from exc
    finally:
        conn.close()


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
                try:
                    wait_for_health(port, process)
                    response = request_fixture_once(port)
                except RuntimeError as exc:
                    log.flush()
                    log.seek(0)
                    raise AssertionError(f'{exc}\n{log.read()[-12000:]}') from exc
                log.flush()
                log.seek(0)
                details = log.read()[-12000:]
                assert response == (200, 'PASS'), f'Local adapter test failed: {response!r}\n{details}'
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=5)


def test_diagnostics_expose_fixture_classification_and_batch_changes(monkeypatch):
    """Simulate misleading metadata to verify diagnostic output, not D1 behavior."""
    import asyncio
    import importlib.util
    import json
    import sys
    from types import ModuleType
    from alive import d1_inbox

    spec = importlib.util.spec_from_file_location(
        'e_d1_diagnostic_double', Path(__file__).with_name('test_e_d1_inbox.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class MisreportedChanges(module.D1Double):
        async def batch(self, statements):
            result = await super().batch(statements)
            if len(statements) == 4:
                result[2]['meta']['changes'] = 0
                result[1]['meta']['changes'] = 0
            return result

    workers = ModuleType('workers')

    class Response:
        def __init__(self, body, status=200):
            self.body, self.status = body, status

    workers.Response = Response
    workers.WorkerEntrypoint = type('WorkerEntrypoint', (), {})
    monkeypatch.setitem(sys.modules, 'workers', workers)
    monkeypatch.setitem(sys.modules, 'd1_inbox', d1_inbox)
    namespace = {}
    exec(compile(WORKER, 'fixture_worker.py', 'exec'), namespace)
    db = MisreportedChanges()
    worker = namespace['Default']()
    worker.env = type('Env', (), {'DB': db})()
    try:
        response = asyncio.run(worker.fetch(type('Request', (), {'url': 'http://localhost/fixture'})()))
        assert response.status == 500
        diagnostic = json.loads(response.body)
        result = next(event for event in diagnostic['events']
                      if event.get('phase') == 'before_forced_rollback')
        assert result['first_created']['repr'] == 'False'
        assert result['duplicate_created']['repr'] == 'False'
        assert any(event.get('batch_length') == 4 for event in diagnostic['events'])
        assert 'original' not in response.body and 'regenerated' not in response.body
    finally:
        db.db.close()


def test_worker_health_route_does_not_access_database(monkeypatch):
    import asyncio
    import sys
    from types import ModuleType, SimpleNamespace
    from alive import d1_inbox

    workers = ModuleType('workers')

    class Response:
        def __init__(self, body, status=200):
            self.body, self.status = body, status

    workers.Response = Response
    workers.WorkerEntrypoint = type('WorkerEntrypoint', (), {})
    monkeypatch.setitem(sys.modules, 'workers', workers)
    monkeypatch.setitem(sys.modules, 'd1_inbox', d1_inbox)
    namespace = {}
    exec(compile(WORKER, 'fixture_worker.py', 'exec'), namespace)
    worker = namespace['Default']()  # Deliberately no env or database.
    result = asyncio.run(worker.fetch(SimpleNamespace(url='http://localhost/health')))
    assert (result.status, result.body) == (200, 'READY')
    unknown = asyncio.run(worker.fetch(SimpleNamespace(url='http://localhost/else')))
    assert unknown.status == 404


@pytest.mark.parametrize('timeout, delay, expected', [
    (5, 2.2, 'success'),  # Slower than the original two-second client timeout.
    (0.05, 0.3, 'ambiguous'),
])
def test_slow_fixture_request_is_never_retried(timeout, delay, expected):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event, Lock, Thread

    paths = []
    lock = Lock()
    fixture_finished = Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            with lock:
                paths.append(self.path)
            if self.path == '/health':
                status, body = 200, b'READY'
            elif self.path == '/fixture':
                time.sleep(delay)
                status, body = 200, b'PASS'
            else:
                status, body = 404, b'NOT FOUND'
            try:
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # Expected when the single fixture request times out.
            finally:
                if self.path == '/fixture':
                    fixture_finished.set()

        def log_message(self, *args):
            pass

    class Alive:
        def poll(self):
            return None

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_port
        wait_for_health(port, Alive(), timeout=3)
        with lock:
            assert paths == ['/health']  # Readiness does not invoke the fixture.
        if expected == 'success':
            assert request_fixture_once(port, timeout=timeout) == (200, 'PASS')
        else:
            with pytest.raises(RuntimeError, match='ambiguous; not retried'):
                request_fixture_once(port, timeout=timeout)
        assert fixture_finished.wait(timeout=5)
        with lock:
            assert paths == ['/health', '/fixture']
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
