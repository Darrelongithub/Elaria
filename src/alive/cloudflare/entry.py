"""Cloudflare Workers entrypoint for the alive layer.

Thin binding adapter: everything durable and every policy decision lives in
``alive.cf_worker`` (testable under CPython); this file only translates
between the Workers runtime (``workers`` SDK) and that core —
``fetch`` -> ``handle_webhook``, ``scheduled`` (Cron Trigger) ->
``handle_scheduled``.

Deploying this is an owner step (account, D1/R2 creation, secrets, Meta
registration, wrangler deploy) — see README.md in this directory. Nothing
here runs at import time beyond class definitions, and the SDK import is
guarded so the module can be imported under CPython for wiring tests
(outside workerd the fallback classes are never instantiated by a runtime).
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

try:  # workerd provides the SDK; CPython test environments do not.
    from workers import Response, WorkerEntrypoint
except ImportError:  # pragma: no cover - exercised only off-Workers
    class WorkerEntrypoint:  # minimal stand-in for import-time wiring tests
        env = None
        ctx = None

    class Response:  # noqa: D101 - fallback shim
        def __init__(self, body=None, status=200, **kwargs):
            self.body = body
            self.status = status

from alive import cf_link
from alive.cf_r2 import to_bytes
from alive.cf_worker import (
    deps_from_env,
    ensure_initialized,
    handle_scheduled,
    handle_webhook,
)


def _headers_dict(request) -> dict:
    headers = getattr(request, "headers", None)
    if headers is None:
        return {}
    try:
        return {str(k): str(v) for k, v in dict(headers).items()}
    except Exception:
        try:
            return {str(k): str(v) for k, v in headers.items()}
        except Exception:
            return {}


def _query_dict(request) -> dict:
    parsed = urlparse(str(getattr(request, "url", "") or ""))
    return {k: v[0] for k, v in parse_qs(parsed.query).items()}


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        deps = deps_from_env(self.env)
        await ensure_initialized(deps)
        method = getattr(request, "method", "GET")
        method = str(getattr(method, "value", method))
        raw = await request.bytes()
        if urlparse(str(request.url)).path == cf_link.PATH:
            status, body = await cf_link.handle(method, _headers_dict(request), to_bytes(raw), deps=deps)
            return Response(body, status=status)
        status, body = await handle_webhook(
            method, _headers_dict(request), to_bytes(raw),
            deps=deps, query=_query_dict(request))
        return Response(body, status=status)

    async def scheduled(self, controller=None, env=None, ctx=None):
        deps = deps_from_env(env if env is not None else self.env)
        await ensure_initialized(deps)
        await handle_scheduled(deps)


__all__ = ["Default"]
