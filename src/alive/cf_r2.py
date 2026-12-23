"""Async R2 sync backend: the Cloudflare replacement for the Drive folder.

The laptop side of the sync contract is unchanged (``assistant.alive_sync``
over an rclone remote); only the host side moves. On the single host the
host pushes envelopes to Drive with rclone (``alive.sync``); a Worker has no
child processes and no filesystem, so the same bucket layout —
``inbox/``, ``commitments/``, ``reminder_log/``, ``receipts/``,
``heartbeat/`` — lives in an R2 bucket bound to the Worker, and the owner's
*laptop* rclone remote points at that bucket (R2 speaks S3; the existing
``RcloneSyncBackend(role="laptop")`` verbs work against bucket paths
unchanged). See ``cloudflare/README.md`` for the owner-side rclone config.

Semantics preserved from ``alive.sync``:

* envelope objects are immutable and hash-named: ``put`` here is
  put-once (an existing object with identical bytes is success, different
  bytes are ``R2ObjectConflict``, never an overwrite);
* ``heartbeat/alive.json`` is the one mutable object: ``put_mutable``;
* the host never deletes from the sync folder — ``delete`` refuses, exactly
  like ``RcloneSyncBackend(role="host")``. Laptop pruning after receipt is
  the laptop's job and happens through its own rclone remote.

``InMemoryR2Bucket`` is the binding-shaped test/dev double (the Worker
equivalent of ``FixtureSyncBackend``): dict-backed, with failure injection
for crash tests. It is labelled a double everywhere and must never be
reported as real R2.
"""

from __future__ import annotations

import re

# Parity with alive.sync._SAFE_NAME (kept local so the Worker import graph
# never pulls in child-process-backed rclone code).
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}\.json$|^LATEST$")


class R2SyncError(RuntimeError):
    pass


class R2ObjectConflict(R2SyncError):
    """The object name already exists with different bytes. The stored bytes
    win; the caller journals and leaves recovery to the sweep/operator."""


class R2ConditionalPutUnsupported(R2SyncError):
    """The bucket binding does not accept conditional-put options
    (``onlyIf``), so put-once cannot be made atomic. Fail closed: the
    caller defers (envelope stays unpushed in D1) instead of risking an
    unconditional overwrite. Never fall back to a plain put here."""


def _check_name(prefix: str, name: str) -> None:
    if prefix.strip("/") != prefix or "/" in prefix or not prefix:
        raise R2SyncError(f"bad prefix {prefix!r}")
    if not _SAFE_NAME.match(name):
        raise R2SyncError(f"bad object name {name!r}")


async def _maybe_await(value):
    if hasattr(value, "__await__"):
        return await value
    return value


def to_bytes(raw) -> bytes:
    """Best-effort JS ArrayBuffer -> bytes conversion for Workers FFI.

    Unverified against workerd in this sandbox (Pyodide download blocked);
    the test doubles return plain bytes, which pass through unchanged. On
    workerd, ``ArrayBuffer`` proxies support ``to_bytes()`` in current SDKs
    (``workers.Request.bytes()`` relies on it)."""
    if isinstance(raw, bytes):
        return raw
    if isinstance(raw, (bytearray, memoryview)):
        return bytes(raw)
    to_bytes_fn = getattr(raw, "to_bytes", None)
    if callable(to_bytes_fn):
        return bytes(to_bytes_fn())
    to_py = getattr(raw, "to_py", None)
    if callable(to_py):
        converted = to_py()
        if isinstance(converted, (bytes, bytearray)):
            return bytes(converted)
    return bytes(raw)


def _field(value, name):
    try:
        return value[name] if isinstance(value, dict) else getattr(value, name)
    except (KeyError, AttributeError, TypeError) as exc:
        raise R2SyncError("malformed R2 result") from exc


class R2SyncBackend:
    """Async sync backend over an R2 bucket binding."""

    name = "r2"
    is_fixture = False

    def __init__(self, bucket):
        self._bucket = bucket

    def _key(self, prefix: str, name: str) -> str:
        _check_name(prefix, name)
        return f"{prefix}/{name}"

    async def _get_bytes(self, key: str) -> bytes | None:
        obj = await _maybe_await(self._bucket.get(key))
        if obj is None:
            return None
        array_buffer = getattr(obj, "arrayBuffer", None)
        if callable(array_buffer):
            return to_bytes(await _maybe_await(array_buffer()))
        body = getattr(obj, "body", None)
        if isinstance(body, (bytes, bytearray)):
            return bytes(body)
        data = getattr(obj, "data", None)
        if isinstance(data, (bytes, bytearray)):
            return bytes(data)
        raise R2SyncError(f"R2 object {key!r} has no readable body")

    async def get(self, prefix: str, name: str) -> bytes:
        data = await self._get_bytes(self._key(prefix, name))
        if data is None:
            raise R2SyncError(f"R2 get failed: no object {prefix}/{name}")
        return data

    async def put_once(self, prefix: str, name: str, data: bytes) -> None:
        """Immutable store: same bytes again is success; different bytes
        under this (hash) name are a conflict, never an overwrite."""
        key = self._key(prefix, name)
        existing_obj = await _maybe_await(self._bucket.head(key))
        if existing_obj is not None:
            existing = await self._get_bytes(key)
            if existing == data:
                return
            raise R2ObjectConflict(f"R2 object {key} exists with different bytes")
        # Atomic create-if-absent via the supported R2 conditional put:
        # `onlyIf: {etagDoesNotMatch: "*"}` stores only when no object
        # exists at the key (competing writers are serialized by R2; a
        # refused precondition resolves null). There is NO unconditional
        # fallback: if the binding rejects the options argument we fail
        # closed rather than risk overwriting another writer's object.
        try:
            put_result = await _maybe_await(self._bucket.put(
                key, data, {"onlyIf": {"etagDoesNotMatch": "*"}}))
        except TypeError as exc:
            raise R2ConditionalPutUnsupported(
                f"R2 binding rejects conditional put for {key}: {exc}") from exc
        if put_result is None:
            # Conditional put refused: the object now exists — accept only
            # on exact byte equality.
            existing = await self._get_bytes(key)
            if existing == data:
                return
            raise R2ObjectConflict(f"R2 object {key} exists with different bytes")
        stored = await self._get_bytes(key)
        if stored != data:
            raise R2ObjectConflict(
                f"R2 object {key} reads back with different bytes after put")

    # Surface parity with alive.sync.SyncBackend.put (immutable prefix).
    async def put(self, prefix: str, name: str, data: bytes) -> None:
        await self.put_once(prefix, name, data)

    async def put_mutable(self, prefix: str, name: str, data: bytes) -> None:
        """Overwrite — heartbeat only. Everything else is put-once."""
        key = self._key(prefix, name)
        await _maybe_await(self._bucket.put(key, data))

    async def list(self, prefix: str) -> list[str]:
        _check_name(prefix, "LATEST")
        names: list[str] = []
        cursor = None
        while True:
            options: dict = {"prefix": f"{prefix}/", "limit": 1000}
            if cursor:
                options["cursor"] = cursor
            try:
                result = await _maybe_await(self._bucket.list(options))
            except TypeError:
                result = await _maybe_await(self._bucket.list({"prefix": f"{prefix}/"}))
            objects = _field(result, "objects")
            for obj in objects:
                key = _field(obj, "key")
                if not isinstance(key, str) or not key.startswith(f"{prefix}/"):
                    continue
                name = key[len(prefix) + 1:]
                if _SAFE_NAME.match(name):
                    names.append(name)
            if not _field(result, "truncated"):
                break
            cursor = _field(result, "cursor")
            if not cursor:
                break
        return sorted(names)

    async def delete(self, prefix: str, name: str) -> bool:
        # Pruning is the LAPTOP's job (after receipts). The host never
        # deletes from the sync folder — enforced here, in code.
        raise R2SyncError("the alive host never deletes from the sync folder")

    def describe(self) -> dict:
        return {"backend": self.name, "kind": "r2"}


# -- test/dev double ------------------------------------------------------------


def _etag_of(data: bytes) -> str:
    import hashlib
    return hashlib.md5(data).hexdigest()  # R2 single-part etag is the MD5


def _epoch_of(value) -> float:
    from datetime import date, datetime, timezone
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day,
                        tzinfo=timezone.utc).timestamp()
    return float(value)


class _InMemoryR2Object:
    def __init__(self, key: str, data: bytes, uploaded: float = 0.0):
        self.key = key
        self.size = len(data)
        self.etag = _etag_of(data)
        self.uploaded = uploaded
        self._data = data

    async def arrayBuffer(self):
        return self._data


class InMemoryR2Bucket:
    """Binding-shaped async double. Test fixture — never a real bucket.

    Failure injection:
    * ``fail_puts``: next N put() calls raise before writing;
    * ``fail_after_write_puts``: next N put() calls write, then raise
      (the ambiguous outcome a crash/network loss produces).
    """

    def __init__(self, data: dict[str, bytes] | None = None):
        self.data: dict[str, bytes] = data if data is not None else {}
        self._uploaded: dict[str, float] = {}
        self.fail_puts = 0
        self.fail_after_write_puts = 0

    def _object(self, key: str):
        return _InMemoryR2Object(key, self.data[key], self._uploaded.get(key, 0.0))

    def _condition_ok(self, key: str, options) -> bool:
        """Evaluate an R2 ``onlyIf`` precondition (real R2 semantics):
        a failed precondition makes put() resolve null and store nothing.
        On a missing key: etagMatches/uploadedAfter fail,
        etagDoesNotMatch/uploadedBefore pass."""
        if not isinstance(options, dict):
            return True
        only_if = options.get("onlyIf")
        if only_if is None and options.get("onlyIfNew"):
            only_if = {"etagDoesNotMatch": "*"}  # legacy test-double spelling
        if not isinstance(only_if, dict):
            return True
        exists = key in self.data
        etag = _etag_of(self.data[key]) if exists else None
        uploaded = self._uploaded.get(key, 0.0)
        for field, wanted in only_if.items():
            if field == "etagMatches":
                if not exists:
                    return False
                if wanted != "*" and str(wanted).strip('"') != etag:
                    return False
            elif field == "etagDoesNotMatch":
                if exists and (wanted == "*" or str(wanted).strip('"') == etag):
                    return False
            elif field == "uploadedBefore":
                if exists and not uploaded < _epoch_of(wanted):
                    return False
            elif field == "uploadedAfter":
                if not exists or not uploaded > _epoch_of(wanted):
                    return False
        return True

    async def head(self, key: str):
        if key not in self.data:
            return None
        return self._object(key)

    async def get(self, key: str, options=None):
        if key not in self.data:
            return None
        return self._object(key)

    async def put(self, key: str, value, options=None):
        if self.fail_puts > 0:
            self.fail_puts -= 1
            raise OSError("injected R2 put failure (before write)")
        if not self._condition_ok(key, options):
            return None
        import time
        data = value if isinstance(value, bytes) else bytes(value)
        self.data[key] = data
        self._uploaded[key] = time.time()
        if self.fail_after_write_puts > 0:
            self.fail_after_write_puts -= 1
            raise OSError("injected R2 put failure (after write)")
        return self._object(key)

    async def list(self, options=None):
        prefix = ""
        limit = 1000
        cursor = None
        if isinstance(options, dict):
            prefix = options.get("prefix", "") or ""
            limit = int(options.get("limit", 1000))
            cursor = options.get("cursor")
        keys = sorted(k for k in self.data if k.startswith(prefix))
        if cursor:
            keys = [k for k in keys if k > cursor]
        page = keys[:limit]
        truncated = len(keys) > limit
        return {
            "objects": [_InMemoryR2Object(k, self.data[k]) for k in page],
            "truncated": truncated,
            "cursor": page[-1] if truncated and page else None,
        }

    async def delete(self, key) -> None:
        if isinstance(key, (list, tuple)):
            for k in key:
                self.data.pop(k, None)
                self._uploaded.pop(k, None)
        else:
            self.data.pop(key, None)
            self._uploaded.pop(key, None)
