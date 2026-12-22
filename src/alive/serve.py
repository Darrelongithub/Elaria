"""Single-host runner: WSGI webhook + one worker thread.

``python -m alive.serve alive.toml`` serves GET/POST ``/webhook`` and runs
``worker.run_once`` every 60 s (retries, recovery, reminders, heartbeat,
retention). It binds loopback by default; putting HTTPS in front of it is the
owner's deployment step. It is never part of the laptop.
"""

from __future__ import annotations

import threading
from urllib.parse import parse_qs

from . import worker
from .config import load_config
from .journal import log_event
from .store import AliveStore
from .sync import FixtureSyncBackend
from .transport import FakeTransport, WhatsAppCloudTransport
from .webhook import handle_request


class AliveWSGIApp:
    def __init__(self, config, store, backend, transport):
        self.config = config
        self.store = store
        self.backend = backend
        self.transport = transport
        # requests and the worker share one SQLite state: one at a time
        self.lock = threading.Lock()

    def tick(self) -> dict:
        with self.lock:
            return worker.run_once(config=self.config, store=self.store,
                                   backend=self.backend, transport=self.transport)

    def __call__(self, environ, start_response):
        method = environ.get("REQUEST_METHOD", "GET")
        path = environ.get("PATH_INFO", "/")
        query = {k: v[0] for k, v in parse_qs(environ.get("QUERY_STRING", "")).items()}
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = -1
        # refuse before reading: an unauthenticated caller controls this number
        if length < 0:
            start_response("400 Bad Request", [("Content-Type", "text/plain")])
            return [b"bad request"]
        if length > self.config.max_body_bytes:
            start_response("413 Payload Too Large", [("Content-Type", "text/plain")])
            return [b"payload too large"]
        raw = environ["wsgi.input"].read(length) if length else b""
        headers = {k[5:].replace("_", "-"): v
                   for k, v in environ.items() if k.startswith("HTTP_")}

        if path not in ("/webhook", "/"):
            start_response("404 Not Found", [("Content-Type", "text/plain")])
            return [b"not found"]

        with self.lock:
            status, body = handle_request(
                method, headers, raw,
                config=self.config, store=self.store, backend=self.backend,
                transport=self.transport, query=query)
        start_response(f"{status} OK" if status < 400 else f"{status} Error",
                       [("Content-Type", "text/plain")])
        return [body]


def main(argv=None) -> int:
    import argparse
    import wsgiref.simple_server

    parser = argparse.ArgumentParser(description="Run the alive layer (dev/owner host)")
    parser.add_argument("config", help="path to alive.toml")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--fixture-remote", default=None,
                        help="local directory standing in for the Drive folder "
                             "(labelled fixture; the real host uses rclone)")
    parser.add_argument("--fake-transport", action="store_true",
                        help="record sends instead of calling Meta (sandbox/dev)")
    parser.add_argument("--tick-seconds", type=float, default=60.0)
    args = parser.parse_args(argv)

    config = load_config(args.config)
    store = AliveStore(config.state_dir)
    if args.fixture_remote:
        backend = FixtureSyncBackend(args.fixture_remote)
    else:
        from .sync import RcloneSyncBackend
        backend = RcloneSyncBackend(remote="elaria-sync", root_folder="elaria-sync")
    transport = (
        FakeTransport(config=config, store=store, enforce_window=True)
        if args.fake_transport
        else WhatsAppCloudTransport(config, store=store)
    )

    app = AliveWSGIApp(config, store, backend, transport)
    log_event(config.state_dir, "serve_started", host=args.host, port=args.port,
              fixture=bool(args.fixture_remote), fake_transport=args.fake_transport)
    def loop() -> None:
        stop = threading.Event()
        while True:
            try:
                app.tick()
            except Exception as exc:
                log_event(config.state_dir, "worker_failed", level="error", error=str(exc))
            stop.wait(args.tick_seconds)

    threading.Thread(target=loop, name="alive-worker", daemon=True).start()
    class QuietHandler(wsgiref.simple_server.WSGIRequestHandler):
        def log_message(self, *a):  # default logs the query string, i.e. verify_token
            pass

    wsgiref.simple_server.make_server(
        args.host, args.port, app, handler_class=QuietHandler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
