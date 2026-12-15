"""BUG-A8 — every Gemini wire path is admitted by the ONE quota table.

The bug: `transcribe_batch()` (SDK Files-upload leg), `transcribe_batch_async()`
and the native-audio render opened provider sessions without passing through
the daily cap. Mock tests never noticed because a non-SDK transport takes the
`_call_once` branch, which *was* capped — the bypass was masked by the double.

What is asserted here (all sandbox, no key, no network, no provider account):

* structural — every method in `gemini_client` that can reach the transport is
  registered in `WIRE_PATHS` and transitively calls `_admit()`, so a NEW path
  cannot ship without deciding which gate pays for it;
* behavioural — each of those paths is refused when the cap is spent, and no
  bytes leave the machine;
* accounting — transcription/TTS attribution is deliberate (housekeeping) but
  NEVER an exemption; diverted provider rows are not charged to Gemini;
* durability — the SDK file leg journals its attempt before the upload (I6).
"""

from __future__ import annotations

import ast
import struct
import types
import wave
from pathlib import Path

import pytest

import assistant.gemini_client as gemini_client
from assistant.config import load_config
from assistant.cost import (
    GATE_GEMINI_DAILY,
    GATE_PROVIDER_BUCKET,
    QUOTA_PATHS,
    QuotaClass,
    QuotaPolicyError,
    classify_purpose,
    iso_now,
    quota_path,
    quota_path_for_purpose,
)
from assistant.gemini_client import GeminiClient, QuotaExhausted, WIRE_PATHS
from assistant.store import Store

SOURCE = Path(gemini_client.__file__)
TRANSCRIBE_MODEL = "gemini-3.5-transcribe"
VOICE_MODEL = "gemini-3.8-live"


# --------------------------------------------------------------- fixtures ---
class _FakeModels:
    def __init__(self):
        self.calls: list[str] = []

    def generate_content(self, *, model, contents, config=None):
        self.calls.append(model)
        return types.SimpleNamespace(text="wire transcript")


class _FakeFiles:
    def __init__(self):
        self.uploads: list[str] = []

    def upload(self, *, file, config=None):
        self.uploads.append(str(file))
        return object()


class FakeSdkTransport(gemini_client._SdkTransport):
    """Same type the live client uses, with a local, call-recording wire."""

    def __init__(self):
        self.files = _FakeFiles()
        self.models = _FakeModels()
        self._client = types.SimpleNamespace(files=self.files, models=self.models)
        self.audio_calls: list[tuple[str, str]] = []

    def list_models(self):
        return [TRANSCRIBE_MODEL, VOICE_MODEL]

    def list_voices(self):
        return ["Flare"]

    def generate_audio(self, model, text, voice_name, *, on_chunk=None):
        self.audio_calls.append((model, voice_name))
        pcm = struct.pack("<800h", *[3000 if i % 2 else -3000 for i in range(800)])
        return {"pcm": pcm, "sample_rate": 24000, "voice_name": voice_name,
                "transcription": text, "transcription_finished": True,
                "usage": {"tokens_in": 4, "tokens_out": 12}}


def _wav(tmp_path: Path, name: str = "a.wav") -> Path:
    path = tmp_path / name
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x01\x00" * 1600)
    return path


def _live_client(tmp_path, transport=None) -> tuple[GeminiClient, Store]:
    config = load_config()
    config.raw["tts"] = {**config.raw["tts"], "backend": "mock",
                         "player": "none",
                         "cache_dir": str(tmp_path / "cache")}
    store = Store(tmp_path / "ledger.db")
    config.gemini_mode = "live"
    config._api_key = "not-a-real-key"
    client = GeminiClient(config, store, transport=transport or FakeSdkTransport())
    client.mode = "live"
    return client, store


def _seed(store: Store, model: str, count: int, *, mode: str = "live",
          purpose: str = "user_turn") -> None:
    for index in range(count):
        store.log_llm_call(
            ts=iso_now(), correlation_id=f"seed-{model}-{index}", role="chat",
            model=model, mode=mode, tokens_in=1, tokens_out=1, tokens_estimated=0,
            audio_seconds=0.0, cost_usd=0.0, latency_ms=1.0, ok=1, verified=None,
            attempt=0, fixture_key="seed", error=None, purpose=purpose,
            is_user_turn=1)


# ------------------------------------------------------- the policy table ---
def _method_calls(node: ast.AST) -> set[str]:
    """Names called as `self.<name>(...)` inside `node` (not nested defs)."""
    names: set[str] = set()

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, inner):  # do not descend into nested defs
            if inner is not node:
                return

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, call):
            func = call.func
            if (isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "self"):
                names.add(func.attr)
            self.generic_visit(call)

    for child in ast.iter_child_nodes(node):
        Visitor().visit(child)
    return names


def _class_methods() -> dict[str, ast.AST]:
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "GeminiClient":
            return {child.name: child for child in node.body
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))}
    raise AssertionError("GeminiClient not found")


def _transport_attrs(node: ast.AST) -> set[str]:
    """Attribute names CALLED through `self._transport...` inside `node`.

    `hasattr`/`getattr` probes are not calls: they cannot reach the wire.
    """
    found: set[str] = set()

    def rooted_in_transport(expr: ast.AST) -> bool:
        while isinstance(expr, ast.Attribute):
            if (isinstance(expr.value, ast.Attribute)
                    and isinstance(expr.value.value, ast.Name)
                    and expr.value.value.id == "self"
                    and expr.value.attr == "_transport"):
                return True
            expr = expr.value
        return False

    for call in ast.walk(node):
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        if isinstance(func, ast.Attribute) and rooted_in_transport(func):
            found.add(func.attr)
    return found


#: Transport plumbing: it can reach the wire, but only on behalf of a caller
#: that has already been admitted. Any method OTHER than a WIRE_PATHS entry
#: using one of these is a bypass, and the test below fails on it.
TRANSPORT_HELPERS = frozenset({
    "_with_backoff", "_with_backoff_async", "_transport_generate",
    "_transport_generate_async",
})

def _admits(method: str, methods: dict[str, ast.AST], seen=None) -> bool:
    """Does `method` reach `_admit()` directly, or through `self.<method>`?"""
    seen = set() if seen is None else seen
    if method in seen or method not in methods:
        return False
    seen.add(method)
    calls = _method_calls(methods[method])
    if "_admit" in calls:
        return True
    return any(_admits(other, methods, seen) for other in calls)


#: Metadata reads that the free tier does not meter (catalogue/model listings).
#: Deliberately tiny and explicit: a GENERATION call may never be added here.
METADATA_CALLS = frozenset({"list_models", "list_voices"})
METADATA_READERS = frozenset({"list_models", "voice_catalogue",
                              "resolve_voice_model"})


def test_every_wire_method_is_registered_and_admitted():
    """A new transport path must declare its policy row AND call `_admit`.

    This is the anti-bypass guard for A8: the bypass existed because a path was
    added next to `_call_once` instead of through it. Registration alone is not
    enough (`WIRE_PATHS` is documentation if nothing checks it), so the method
    must also REACH `_admit()` — the only door to the cap.
    """
    methods = _class_methods()
    direct = {name: _transport_attrs(node) for name, node in methods.items()}
    wire = {name for name, attrs in direct.items()
            if attrs - METADATA_CALLS and name not in TRANSPORT_HELPERS}
    assert wire <= set(WIRE_PATHS), (
        "these methods can reach the wire but are not in WIRE_PATHS: "
        f"{sorted(wire - set(WIRE_PATHS))}")
    metadata = {name for name, attrs in direct.items()
                if attrs and not attrs - METADATA_CALLS}
    assert metadata <= METADATA_READERS, (
        f"unregistered metadata readers: {sorted(metadata - METADATA_READERS)}")
    helper_users = {name for name, node in methods.items()
                    if name not in TRANSPORT_HELPERS
                    and _method_calls(node) & TRANSPORT_HELPERS}
    assert helper_users <= set(WIRE_PATHS), (
        "these methods use the transport plumbing without being registered: "
        f"{sorted(helper_users - set(WIRE_PATHS))}")
    for name, path_key in WIRE_PATHS.items():
        assert name in methods, f"WIRE_PATHS names a missing method {name!r}"
        assert _admits(name, methods), (
            f"{name}() reaches the transport without `_admit()` — a silent "
            "quota bypass")
        if path_key is None:
            # Shared multi-purpose dispatcher: the row comes from the call's
            # purpose. `_path_for` is the resolver, and it is in `_admit`'s path.
            assert "_path_for" in _method_calls(methods[name]) or \
                "_admit" in _method_calls(methods[name])
            continue
        assert path_key in QUOTA_PATHS, (
            f"WIRE_PATHS[{name!r}] names unknown policy path {path_key!r}")
        assert quota_path(path_key).gemini_gated, (
            f"{name}() is a Gemini wire call but {path_key!r} is not billed to "
            "the Gemini daily cap")


def test_policy_table_classifies_every_ledger_purpose_in_the_source():
    """Every `purpose=` a real ledger writer passes is a table row.

    Walks the modules that journal or route model calls. An unclassified
    purpose is still CHARGED (that is the point of `_admit`), but the owner's
    report would group it as anonymous housekeeping — so this test fails loudly
    while the addition is still local.
    """
    ledger_writers = (
        "cleanup.py", "daemon.py", "offline_queue.py", "planner_llm.py",
        "transcribe.py", "errand.py", "phone_service.py", "nus_pointer.py",
        "gemini_client.py", "provider_router.py", "reach/summarise.py",
    )
    root = SOURCE.parent
    inspected: list[str] = []
    unclassified: list[str] = []
    for relative in ledger_writers:
        path = root / relative
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.keyword) or node.arg != "purpose":
                continue
            value = node.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                purpose = value.value
            elif isinstance(value, ast.JoinedStr) and value.values:
                head = value.values[0]
                if not (isinstance(head, ast.Constant)
                        and isinstance(head.value, str)):
                    continue
                purpose = head.value
            else:
                continue
            inspected.append(purpose)
            if quota_path_for_purpose(purpose) is None:
                unclassified.append(f"{relative}: purpose={purpose!r}")
    # Guard against a vacuous scan (a refactor that stops finding purposes).
    assert len(set(inspected)) >= 9, sorted(set(inspected))
    assert not unclassified, (
        "purposes with no row in cost.QUOTA_PATHS: " + "; ".join(sorted(set(unclassified))))


def test_the_table_separates_attribution_from_the_gate():
    """Housekeeping is attribution, never an exemption."""
    for row in QUOTA_PATHS.values():
        assert row.gates, f"{row.key} records no gate"
        if row.quota_class is QuotaClass.PROVIDER_BUCKET:
            assert GATE_PROVIDER_BUCKET in row.gates
        else:
            assert GATE_GEMINI_DAILY in row.gates
    tts = quota_path("voice_speech")
    assert tts.quota_class is QuotaClass.HOUSEKEEPING
    assert tts.gemini_gated, "TTS has no separate allowance on the free tier"
    # The mixed path proves "either gate, never neither".
    errand = classify_purpose("errand:7:step:2:content.analyze")
    assert errand.key == "errand_analyze" and len(errand.gates) == 2
    with pytest.raises(QuotaPolicyError):
        quota_path("no_such_path")


# ------------------------------------------------- behavioural enforcement ---
def test_batch_transcription_is_refused_when_the_cap_is_spent(tmp_path):
    """A8: the SDK Files-upload leg used to call the wire past the cap."""
    client, store = _live_client(tmp_path)
    try:
        client.config.raw["quota"]["models"]["transcribe-batch"]["rpd"] = 1
        client._quota_by_family = {
            row["model"].lower().replace("_", "-"): row
            for row in gemini_client.quota_rows(client.config.section("quota"))}
        _seed(store, TRANSCRIBE_MODEL, 1)
        transport = client._transport
        with pytest.raises(QuotaExhausted, match="daily|quota"):
            client.transcribe_batch(_wav(tmp_path))
        assert transport.files.uploads == [], "no byte may leave after a refusal"
        assert transport.models.calls == []
    finally:
        store.close()


async def test_async_batch_transcription_is_refused_when_the_cap_is_spent(tmp_path):
    client, store = _live_client(tmp_path)
    try:
        client.config.raw["quota"]["models"]["transcribe-batch"]["rpd"] = 1
        client._quota_by_family = {
            row["model"].lower().replace("_", "-"): row
            for row in gemini_client.quota_rows(client.config.section("quota"))}
        _seed(store, TRANSCRIBE_MODEL, 1)
        transport = client._transport
        with pytest.raises(QuotaExhausted, match="daily|quota"):
            await client.transcribe_batch_async(_wav(tmp_path))
        assert transport.files.uploads == []
        assert transport.models.calls == []
    finally:
        store.close()


def test_native_audio_render_is_refused_when_the_cap_is_spent(tmp_path):
    """A8: the render opens a Live session — it must be admitted first."""
    client, store = _live_client(tmp_path)
    try:
        store.log_llm_call(
            ts=iso_now(), correlation_id="cap", role="voice", model=VOICE_MODEL,
            mode="live", tokens_in=0, tokens_out=0, tokens_estimated=0,
            audio_seconds=1.0, cost_usd=0.0, latency_ms=1.0, ok=1, verified=None,
            attempt=0, fixture_key=None, error=None,
            purpose="housekeeping:voice_speech", is_user_turn=0)
        client._daily_cap = 1
        transport = client._transport
        with pytest.raises(QuotaExhausted):
            client.generate_voice("On it.")
        assert transport.audio_calls == [], "no Live session may be opened"
    finally:
        store.close()


def test_tts_is_charged_to_the_same_daily_cap_as_chat(tmp_path):
    """Documented choice: native audio counts like any other Gemini request.

    The free tier gives the voice no separate allowance and the owner has
    stated none, so inventing a discount (or a surcharge) would be a pricing
    claim. What the ledger DOES record is the truthful attribution: the render
    is housekeeping, not a user turn, and it carries the measured audio seconds.
    """
    client, store = _live_client(tmp_path)
    try:
        client.generate_voice("On it.")
        client.generate_voice("Again.")
        rows = store.recent_llm_calls(5)
        voice_rows = [row for row in rows if row["role"] == "voice"]
        assert len(voice_rows) == 2
        for row in voice_rows:
            assert row["purpose"] == "housekeeping:voice_speech"
            assert row["is_user_turn"] == 0
            assert row["audio_seconds"] > 0
        # Two calls, one shared counter: the same cap `_check_daily_cap` reads.
        assert client.store.calls_since(iso_now()) >= 2
        client._daily_cap = 2
        with pytest.raises(QuotaExhausted):
            client.generate_voice("Third.")
    finally:
        store.close()


def test_transcription_attribution_is_housekeeping_and_still_charged(tmp_path):
    """Verified, not assumed: batch transcription is housekeeping attribution.

    It is the EARS, not a conversational turn, so it is not counted as a user
    turn — but it is charged to the same cap. The row is the proof of both.
    """
    client, store = _live_client(tmp_path)
    try:
        result = client.transcribe_batch(_wav(tmp_path))
        assert result["backend"] == "gemini_batch"
        row = store.recent_llm_calls(1)[0]
        assert row["purpose"] == "housekeeping:transcribe_batch"
        assert row["is_user_turn"] == 0
        assert row["model"] == TRANSCRIBE_MODEL
        assert client.store.calls_since(iso_now()) >= 1
    finally:
        store.close()


def test_diverted_provider_rows_are_not_charged_to_the_gemini_cap(tmp_path):
    """A3: the enforcer and the ladder must count the same calls."""
    from assistant.cost import gemini_calls_since

    from assistant.cost import ensure_provider_ledger, finalize_provider_call, \
        reserve_provider_call

    _, store = _live_client(tmp_path)
    try:
        ensure_provider_ledger(store)
        _seed(store, VOICE_MODEL, 2)
        # A diverted row exactly as ProviderRouter writes it.
        row_id = reserve_provider_call(
            store, provider="groq", capability="material", role="material",
            model="llama-test", purpose="housekeeping:organise:tier1",
            correlation_id="diverted", quota_bucket="groq:llama-test:1970-01-01",
            mode="live")
        finalize_provider_call(store, row_id, ok=True, tokens_in=5, tokens_out=5)
        assert store.calls_since(iso_now()) == 3      # the ledger's raw count
        assert gemini_calls_since(store, iso_now()) == 2   # the Gemini cap's count
        assert gemini_calls_since(store, iso_now(), model=VOICE_MODEL) == 2
    finally:
        store.close()


def test_a_path_billed_to_the_provider_bucket_is_refused_by_the_client(tmp_path):
    client, store = _live_client(tmp_path)
    try:
        with pytest.raises(QuotaPolicyError, match="provider bucket"):
            client._admit("pointer_grounding", "llama-test")
    finally:
        store.close()


def test_mock_mode_spends_no_provider_capacity(tmp_path):
    config = load_config()
    store = Store(tmp_path / "mock.db")
    try:
        client = GeminiClient(config, store)
        assert client.mode == "mock"
        client._daily_cap = 0
        # Mock mode has no wire call to meter; the ledger row still lands.
        assert client._admit("chat_turn", "gemini-3.5-flash-lite").gemini_gated
    finally:
        store.close()


# ------------------------------------------------------ write-ahead (I6) -----
class _ProbingTransport(FakeSdkTransport):
    """Asserts the attempt is journaled BEFORE the upload touches the wire."""

    def __init__(self, store: Store):
        super().__init__()
        self.store = store
        self.rows_at_upload: list[tuple] = []

    def upload(self, *, file, config=None):  # pragma: no cover - via _FakeFiles
        raise AssertionError("unused")

    def _client_factory(self):  # pragma: no cover - readability only
        return None


def test_sdk_file_leg_journals_the_attempt_before_the_upload(tmp_path):
    """I6/A8: a crash mid-upload must not leave the call invisible."""
    client, store = _live_client(tmp_path)
    rows_seen: list[tuple] = []

    class Files:
        def upload(self, *, file, config=None):
            rows_seen.extend(
                tuple(row) for row in store._conn.execute(
                    "SELECT model, purpose, error FROM llm_calls").fetchall())
            return object()

    class Models:
        def generate_content(self, *, model, contents, config=None):
            return types.SimpleNamespace(text="wire transcript")

    client._transport._client = types.SimpleNamespace(files=Files(), models=Models())
    try:
        result = client.transcribe_batch(_wav(tmp_path))
        assert result["text"] == "wire transcript"
        assert rows_seen, "the attempt must exist in the ledger before upload"
        pending = [row for row in rows_seen if row[2]]
        assert pending and pending[0][1] == "housekeeping:transcribe_batch"
        # ...and the row is closed afterwards, not left pending.
        row = store.recent_llm_calls(1)[0]
        assert row["ok"] == 1 and row["error"] is None
        assert row["tokens_out"] > 0
    finally:
        store.close()


def test_voice_model_stamp_is_private(tmp_path, monkeypatch):
    """A8/I5: `assist voice models` must not create world-readable state."""
    import os
    import stat

    client, store = _live_client(tmp_path)
    try:
        old = os.umask(0o022)
        try:
            client._record_model_verification({"models": ["m"], "catalogue": {}})
        finally:
            os.umask(old)
        state = client.config.state_dir
        stamp = state / "voice-models-verified.json"
        assert stat.S_IMODE(state.stat().st_mode) == 0o700
        assert stat.S_IMODE(stamp.stat().st_mode) == 0o600
    finally:
        store.close()
