"""BUG-A3 / A4 / A12 — one enforceable provider-quota accounting seam.

Sandbox only: every adapter below is a fixture callback, every clock is a
lambda, no provider account, key, endpoint or credential is touched.

Reproduced bugs this file pins down:

* A3.1 — two `ProviderRouter` instances over the same state file each rewrote it
  from their own memory, so one pointer reservation erased the organiser's day
  (measured 5 → 1 in the hunt).
* A3.2 — `material()` swallowed a 429 into a bare release: no cooldown landed,
  so callers immediately hammered the rate-limited provider again.
* A3.3 — `personality()` leaked its RPD reservation on `AdapterFailure` /
  `LedgerWriteError`, permanently burning the owner's 20/day escalation budget.
* A3.4 — `assist cost` said "G0 — both pinned Gemini routes available" while
  `GeminiClient._check_daily_cap` was refusing every call.
* A4  — `rpd = inf` validated clean and made `used + cost > cap`永远 False.
* A12 — `_dispatch()` hardcoded `is_user_turn=False` and `cost_usd=0.0`, and
  `rpm`/`tpm`/`tpd`/`reset_tz` were parsed, validated and never enforced.
"""

from __future__ import annotations

import threading
import time

import pytest

from assistant.cost import (
    ProviderModelCap,
    ensure_provider_ledger,
    iso_now,
    parse_provider_quota_rows,
    provider_cost_report,
)
from assistant.model_registry import CHAT_INTENT, ESCALATION
from assistant.provider_router import (
    AdapterFailure,
    CallbackAdapter,
    Capability,
    ProviderDisabledError,
    ProviderResult,
    ProviderRouter,
    ProviderRoutingError,
    ProviderUnavailable,
    QuietStatus,
    QuotaClaim,
    QuotaState,
    RateLimited,
)
from assistant.store import Store

MODEL = "llama-test"
GROQ_ROW = {
    "enabled": True, "verified": True, "verified_at": "2026-11-25",
    "verified_source": "owner's account limits page (fixture evidence)",
    "plan": "free", "no_card_required": True,
    "terms_reviewed_at": "2026-11-25",
    "data_use_policy": "owner-reviewed (fixture)",
    "models": {MODEL: {"rpd": 100, "billing_unit": "requests_tokens"}},
}


def _store(tmp_path) -> Store:
    return Store(tmp_path / "ledger.db")


def _result(req, text="fixture material", **kwargs):
    return ProviderResult(
        text=text, model=kwargs.pop("model", req.model),
        provider=kwargs.pop("provider", req.provider),
        usage={"tokens_in": 11, "tokens_out": 7}, request_id="fixture-req",
        **kwargs)


def _router(config, store, tmp_path, *, gemini_fn=None, adapters=(), clock=None,
            rows=None):
    calls: list[str] = []

    def default_gemini(req):
        calls.append(req.model)
        return _result(req, text="in my own words")

    router = ProviderRouter(
        config, store,
        adapters=[CallbackAdapter("gemini", gemini_fn or default_gemini,
                                  (Capability.PERSONALITY,)), *adapters],
        state_path=tmp_path / "router-state.json",
        clock=clock or (lambda: 1000.0))
    return router, calls


def _material_adapter(fn=None):
    return CallbackAdapter(
        "groq", fn or (lambda req: _result(req)), (Capability.MATERIAL,))


# ------------------------------------------------------- A3.1: shared state --
def test_a_second_router_instance_can_no_longer_erase_the_first_ones_spend(config, tmp_path):
    """The daemon's pointer router must not clobber the organiser's day."""
    config.raw["quota"]["providers"] = {"groq": dict(GROQ_ROW)}
    store = _store(tmp_path)
    try:
        organiser, _ = _router(config, store, tmp_path,
                               adapters=(_material_adapter(),))
        pointer, _ = _router(config, store, tmp_path, adapters=(_material_adapter(),))
        for _ in range(5):
            organiser.material("groq", MODEL, "housekeeping:organise:tier1", "x")
        bucket = QuotaState.bucket("groq", MODEL, 1000.0)
        assert organiser.state.used(bucket) == 5.0

        # The daemon's long-lived instance has never seen those 5 calls.
        pointer.material("groq", MODEL, "nus_pointer.grounding", "y")
        assert organiser.state.used(bucket) == 6.0
        assert pointer.state.used(bucket) == 6.0
        # ...and the spend survives a restart of either instance.
        fresh, _ = _router(config, store, tmp_path, adapters=(_material_adapter(),))
        assert fresh.state.used(bucket) == 6.0
    finally:
        store.close()


def test_two_processes_cannot_interleave_a_reservation(config, tmp_path):
    """Concurrency: 40 reservations across 4 instances honour one cap exactly."""
    store = _store(tmp_path)
    state = tmp_path / "shared-state.json"
    granted: list[int] = []
    lock = threading.Lock()
    try:
        routers = [
            ProviderRouter(config, store, adapters=[], state_path=state,
                           clock=lambda: 1000.0)
            for _ in range(4)]
        bucket = QuotaState.bucket("groq", MODEL, 1000.0)

        def worker(index: int) -> None:
            for _ in range(10):
                try:
                    routers[index].state.reserve(bucket, 5.0, now=1000.0)
                except ProviderUnavailable:
                    continue
                with lock:
                    granted.append(1)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        assert not any(thread.is_alive() for thread in threads)
        assert len(granted) == 5
        for router in routers:
            assert router.state.used(bucket) == 5.0
        import json

        on_disk = json.loads(state.read_text())["buckets"][bucket]["used"]
        assert on_disk == 5.0
    finally:
        store.close()


def test_a_multi_limit_reservation_is_all_or_nothing(config, tmp_path):
    """A call inside its day budget but outside its minute budget spends nothing."""
    store = _store(tmp_path)
    try:
        state = QuotaState(tmp_path / "state.json", clock=lambda: 1000.0)
        day = QuotaState.bucket("groq", MODEL, 1000.0)
        minute = QuotaState.window_bucket("groq", MODEL, "rpm", 1000.0)
        state.reserve_many((QuotaClaim(day, 10, 1.0),
                            QuotaClaim(minute, 2, 1.0)), now=1000.0)
        state.reserve_many((QuotaClaim(day, 10, 1.0),
                            QuotaClaim(minute, 2, 1.0)), now=1000.0)
        with pytest.raises(ProviderUnavailable, match="rpm|exhausted"):
            state.reserve_many((QuotaClaim(day, 10, 1.0),
                                QuotaClaim(minute, 2, 1.0)), now=1000.0)
        # The day budget was NOT consumed by the refused attempt.
        assert state.used(day) == 2.0
        assert state.used(minute) == 2.0
        # The next minute is a fresh window; the day budget carries over.
        later = 1000.0 + 90.0
        state.reserve_many(
            (QuotaClaim(day, 10, 1.0),
             QuotaClaim(QuotaState.window_bucket("groq", MODEL, "rpm", later), 2, 1.0)),
            now=later)
        assert state.used(day) == 3.0
        assert state.used(QuotaState.window_bucket(
            "groq", MODEL, "rpm", later)) == 1.0
    finally:
        store.close()


# ------------------------------------------------------------ A3.2: 429 ------
def test_material_429_parks_the_bucket_in_cooldown(config, tmp_path):
    """A3.2: the 429 must leave `cooldown_until` set, not just a release."""
    config.raw["quota"]["providers"] = {"groq": dict(GROQ_ROW)}

    attempts: list[int] = []

    def limited(req):
        attempts.append(1)
        if len(attempts) == 1:
            raise RateLimited("fixture 429", retry_after=120)
        return _result(req)

    now = [1000.0]
    store = _store(tmp_path)
    try:
        router, _ = _router(config, store, tmp_path, clock=lambda: now[0],
                            adapters=(_material_adapter(limited),))
        with pytest.raises(RateLimited):
            router.material("groq", MODEL, "housekeeping:organise:tier1", "x")
        bucket = QuotaState.bucket("groq", MODEL, 1000.0)
        snapshot = router.state.snapshot(now=1000.0)
        assert snapshot[bucket]["cooldown_until"] == 1120.0
        assert snapshot[bucket]["in_cooldown"] is True
        # The refused call spent nothing...
        assert snapshot[bucket]["used"] == 0.0
        # ...and the next caller is refused locally instead of re-hitting it.
        with pytest.raises(ProviderUnavailable, match="cooldown"):
            router.material("groq", MODEL, "housekeeping:organise:tier1", "x")
        # The cooldown expires: routing resumes with the day budget intact.
        now[0] = 1200.0
        envelope = router.material("groq", MODEL, "housekeeping:organise:tier1", "x")
        assert envelope.content == "fixture material"
        assert len(attempts) == 2, "the cooled-down attempt never reached the wire"
    finally:
        store.close()


def test_material_releases_the_reservation_on_a_non_429_failure(config, tmp_path):
    config.raw["quota"]["providers"] = {"groq": dict(GROQ_ROW)}

    def broken(req):
        raise AdapterFailure("fixture network timeout")

    store = _store(tmp_path)
    try:
        router, _ = _router(config, store, tmp_path,
                            adapters=(_material_adapter(broken),))
        for _ in range(3):
            with pytest.raises(AdapterFailure):
                router.material("groq", MODEL, "housekeeping:organise:tier1", "x")
        assert router.state.used(QuotaState.bucket("groq", MODEL, 1000.0)) == 0.0
    finally:
        store.close()


# --------------------------------------------------- A3.3: personality leak ---
def test_personality_releases_the_reservation_on_a_transport_failure(config, tmp_path):
    """A3.3: one network timeout must not burn a slot of the 20/day flash cap."""

    def failing(req):
        raise AdapterFailure("fixture network timeout")

    store = _store(tmp_path)
    try:
        router, _ = _router(config, store, tmp_path, gemini_fn=failing)
        result = router.personality("escalation", "hi")
        assert isinstance(result, QuietStatus)
        used = router.state.used(QuotaState.bucket("gemini", ESCALATION, 1000.0))
        assert used == 0.0, "a transport failure must not spend the day's budget"
    finally:
        store.close()


def test_personality_429_cools_down_without_spending(config, tmp_path):
    def limited(req):
        raise RateLimited("fixture 429", retry_after=60)

    store = _store(tmp_path)
    try:
        router, _ = _router(config, store, tmp_path, gemini_fn=limited)
        router.personality("escalation", "hi")
        bucket = QuotaState.bucket("gemini", ESCALATION, 1000.0)
        snapshot = router.state.snapshot(now=1000.0)
        assert snapshot[bucket]["in_cooldown"] is True
        assert snapshot[bucket]["used"] == 0.0
        assert router.ladder_state(now=1000.0)["gemini_flash"] is False
    finally:
        store.close()


# -------------------------------------------- A3.4: the ladder cannot lie ----
def test_ladder_agrees_with_the_gemini_daily_cap(config, tmp_path):
    """`assist cost` said G0 while every chat turn was being refused."""
    from assistant.gemini_client import GeminiClient, QuotaExhausted

    store = _store(tmp_path)
    try:
        config.raw["quota"]["models"]["flash-lite"]["rpd"] = 1
        config.raw["quota"]["models"]["flash-lite"].pop("rpd_cap", None)
        client = GeminiClient(config, store)
        for index in range(1):
            store.log_llm_call(
                ts=iso_now(), correlation_id=f"chat-{index}", role="chat",
                model=CHAT_INTENT, mode="live", tokens_in=1, tokens_out=1,
                tokens_estimated=0, audio_seconds=0.0, cost_usd=0.0,
                latency_ms=1.0, ok=1, verified=None, attempt=0,
                fixture_key=None, error=None, purpose="user_turn",
                is_user_turn=1)
        router, calls = _router(config, store, tmp_path)
        with pytest.raises(QuotaExhausted):
            client._check_daily_cap(CHAT_INTENT)
        ladder = router.ladder_state(now=time.time())
        assert ladder["gemini_flash_lite"] is False, (
            "the ladder claimed availability the enforcer refuses")
        assert ladder["level"] != "G0", (
            f"G0 claims both pinned routes are available: {ladder['reason']}")
        assert calls == []
    finally:
        store.close()


# -------------------------------------------------- A4: hostile cap values ---
@pytest.mark.parametrize("cap", [float("inf"), float("nan"), -1, 0, None, True, "10"])
def test_reserve_refuses_a_hostile_cap(config, tmp_path, cap):
    """inf/nan/negative/zero caps grant nothing — the reservation is refused."""
    state = QuotaState(tmp_path / "state.json", clock=lambda: 1000.0)
    bucket = QuotaState.bucket("groq", MODEL, 1000.0)
    with pytest.raises((ProviderUnavailable, ProviderRoutingError)):
        state.reserve(bucket, cap, now=1000.0)
    assert state.used(bucket) == 0.0
    assert not (tmp_path / "state.json").exists()


@pytest.mark.parametrize("cost", [float("inf"), float("nan"), -1.0, 0.0])
def test_reserve_refuses_a_hostile_cost(config, tmp_path, cost):
    state = QuotaState(tmp_path / "state.json", clock=lambda: 1000.0)
    with pytest.raises(ProviderUnavailable):
        state.reserve(QuotaState.bucket("groq", MODEL, 1000.0), 10, now=1000.0,
                      cost=cost)


def test_an_infinite_provider_cap_never_reaches_the_router(config, tmp_path):
    """A4: `rpd = inf` used to arrive as a runnable row with no limit."""
    quota = {"providers": {"groq": {
        **GROQ_ROW, "models": {MODEL: {"rpd": float("inf")}}}}}
    rows, errors = parse_provider_quota_rows(quota)
    assert any("FINITE" in error for error in errors), errors
    assert not rows["groq"].runnable
    assert rows["groq"].cap_for(MODEL) is None
    assert ProviderModelCap(rpd=float("inf")).cap("rpd") is None
    assert ProviderModelCap(rpd=float("nan")).cap("rpd") is None
    assert ProviderModelCap(rpd=0).cap("rpd") is None

    store = _store(tmp_path)
    try:
        config.raw["quota"]["providers"] = quota["providers"]
        router, _ = _router(config, store, tmp_path,
                            adapters=(_material_adapter(),))
        with pytest.raises(ProviderDisabledError):
            router.material("groq", MODEL, "housekeeping:organise:tier1", "x")
    finally:
        store.close()


def test_reset_tz_must_name_a_real_zone(config):
    quota = {"providers": {"groq": {
        **GROQ_ROW,
        "models": {MODEL: {"rpd": 100, "reset_tz": "Mars/Olympus"}}}}}
    rows, errors = parse_provider_quota_rows(quota)
    assert any("reset_tz" in error for error in errors), errors
    assert not rows["groq"].runnable


# ------------------------------------------------- A12: windows + ledger -----
def test_rpm_tpm_tpd_and_reset_tz_are_enforced(config, tmp_path):
    """A12: the parsed caps must actually gate dispatch."""
    config.raw["quota"]["providers"] = {"groq": {
        **GROQ_ROW,
        "models": {MODEL: {"rpd": 100, "rpm": 2, "tpm": 100_000, "tpd": 100_000,
                           "reset_tz": "UTC"}}}}
    store = _store(tmp_path)
    try:
        now = [1000.0]
        router, _ = _router(config, store, tmp_path, clock=lambda: now[0],
                            adapters=(_material_adapter(),))
        router.material("groq", MODEL, "housekeeping:organise:tier1", "x")
        router.material("groq", MODEL, "housekeeping:organise:tier1", "x")
        with pytest.raises(ProviderUnavailable, match="rpm|exhausted"):
            router.material("groq", MODEL, "housekeeping:organise:tier1", "x")
        rpm_bucket = QuotaState.window_bucket("groq", MODEL, "rpm", now[0])
        assert router.state.used(rpm_bucket) == 2.0
        assert router.state.used(QuotaState.bucket("groq", MODEL, now[0])) == 2.0

        # Next minute: the rpm window is fresh, the day budget is not.
        now[0] += 90.0
        router.material("groq", MODEL, "housekeeping:organise:tier1", "x")
        assert router.state.used(QuotaState.bucket("groq", MODEL, now[0])) == 3.0
    finally:
        store.close()


def test_tpm_settles_the_measured_tokens(config, tmp_path):
    config.raw["quota"]["providers"] = {"groq": {
        **GROQ_ROW, "models": {MODEL: {"rpd": 100, "tpm": 12, "tpd": 10_000}}}}

    def heavy(req):
        return ProviderResult(text="ok", model=req.model, provider=req.provider,
                             usage={"tokens_in": 500, "tokens_out": 500},
                             request_id="r1")

    store = _store(tmp_path)
    try:
        now = [1000.0]
        router, _ = _router(config, store, tmp_path, clock=lambda: now[0],
                            adapters=(_material_adapter(heavy),))
        router.material("groq", MODEL, "housekeeping:organise:tier1", "small prompt")
        tpm = QuotaState.window_bucket("groq", MODEL, "tpm", now[0])
        # Settled with the MEASURED 1000 tokens, not the tiny input estimate.
        assert router.state.used(tpm) == 1000.0
        # The window is now over its 12-token cap: the next call refuses.
        with pytest.raises(ProviderUnavailable, match="tpm|exhausted"):
            router.material("groq", MODEL, "housekeeping:organise:tier1", "small")
    finally:
        store.close()


def test_reset_tz_grades_the_day_bucket_in_the_owner_zone(config, tmp_path):
    """A fixed UTC instant can be two different days two zones over."""
    instant = 1000.0
    utc_key = QuotaState.bucket("groq", MODEL, instant, "UTC")
    la_key = QuotaState.bucket("groq", MODEL, instant, "America/Los_Angeles")
    tokyo_key = QuotaState.bucket("groq", MODEL, instant, "Asia/Tokyo")
    assert utc_key.endswith("1970-01-01")
    assert la_key.endswith("1969-12-31")
    assert tokyo_key.endswith("1970-01-01")
    # Absent/blank keeps the historical key shape: existing files load.
    assert QuotaState.bucket("groq", MODEL, instant) == utc_key
    assert QuotaState.bucket("groq", MODEL, instant, "") == utc_key


def test_routed_personality_call_is_a_user_turn_with_a_shadow_cost(config, tmp_path):
    """A12: `is_user_turn=False` / `cost_usd=0.0` were hardcoded."""
    store = _store(tmp_path)
    try:
        router, _ = _router(config, store, tmp_path)
        response = router.personality("chat", "hello", purpose="phone.draft")
        assert response.text == "in my own words"
        row = [r for r in store.recent_llm_calls(5)
               if r["capability"] == "personality"][0]
        assert row["purpose"] == "phone.draft"
        assert row["is_user_turn"] == 1, "an SMS draft is the owner's own words"
        assert row["cost_usd"] > 0.0, "a routed call must carry its shadow cost"
        assert row["mode"] == config.gemini_mode, (
            "a routed row must not claim 'mock' unless the process is in mock")
        # An explicit override still wins: the mode is not a literal.
        router.personality("chat", "hello", purpose="user_turn", mode="record")
        row = [r for r in store.recent_llm_calls(5)
               if r["capability"] == "personality"][0]
        assert row["mode"] == "record"
    finally:
        store.close()


def test_housekeeping_routed_call_stays_housekeeping(config, tmp_path):
    config.raw["quota"]["providers"] = {"groq": dict(GROQ_ROW)}
    store = _store(tmp_path)
    try:
        router, _ = _router(config, store, tmp_path,
                            adapters=(_material_adapter(),))
        router.material("groq", MODEL, "housekeeping:organise:tier1", "x")
        row = [r for r in store.recent_llm_calls(5)
               if r["capability"] == "material"][0]
        assert row["is_user_turn"] == 0
        assert row["purpose"] == "housekeeping:organise:tier1"
        assert row["cost_usd"] > 0.0
    finally:
        store.close()


def test_an_adapter_that_ledgers_its_own_call_is_not_priced_twice(config, tmp_path):
    """The phone lane delegates to GeminiClient, which already writes the cost."""
    store = _store(tmp_path)
    try:
        def delegating(req):
            return _result(req, text="own cost", records_own_cost=True)

        router, _ = _router(config, store, tmp_path, gemini_fn=delegating)
        router.personality("chat", "hello")
        row = [r for r in store.recent_llm_calls(5)
               if r["capability"] == "personality"][0]
        assert row["cost_usd"] == 0.0, "delegated calls keep one costed row"
    finally:
        store.close()


def test_provider_cost_report_counts_the_routed_rows(config, tmp_path):
    """The owner surface sees the same ledger the enforcer uses."""
    config.raw["quota"]["providers"] = {"groq": dict(GROQ_ROW)}
    store = _store(tmp_path)
    try:
        ensure_provider_ledger(store)
        router, _ = _router(config, store, tmp_path,
                            adapters=(_material_adapter(),))
        router.material("groq", MODEL, "reach:summarise", "x")
        report = provider_cost_report(store)
        assert report["providers"] == ["groq"]
        assert report["rows"][0]["purpose"] == "reach:summarise"
        assert report["rows"][0]["shadow_usd"] > 0.0
    finally:
        store.close()


def test_state_file_and_lock_are_private(config, tmp_path):
    import stat

    store = _store(tmp_path)
    try:
        state_path = tmp_path / "private" / "router-state.json"
        router = ProviderRouter(config, store, adapters=[], state_path=state_path,
                                clock=lambda: 1000.0)
        router.state.reserve(QuotaState.bucket("groq", MODEL, 1000.0), 5.0,
                             now=1000.0)
        assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(state_path.parent.stat().st_mode) == 0o700
        lock = state_path.with_name(state_path.name + ".lock")
        assert stat.S_IMODE(lock.stat().st_mode) == 0o600
    finally:
        store.close()
