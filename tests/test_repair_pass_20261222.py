from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone

from assistant.alive_sync import line_status
from assistant.config import _number_error, load_config, validate_config
from assistant.cost import parse_provider_quota_rows
from assistant.planner_llm import _parse_batch
from assistant.safety_journal import JOURNAL_VERSION, JournalLog
from assistant import alive_sync
from alive import heartbeat as alive_heartbeat
from alive.config import AliveConfig
from alive.sync import FixtureSyncBackend


def test_planner_accepts_valid_array_with_trailing_bracket_text():
    entry = {"path": "/r/a.txt", "dest": "Finance", "confidence": 0.9,
             "reason": "closing bracket ] is ordinary text"}
    response = "Here is the result:\n" + json.dumps([entry]) + "\nDone ]"
    assert _parse_batch(response, {"Finance"}, {"/r/a.txt"}) == [entry]


def test_planner_does_not_accept_incomplete_array_even_with_later_array():
    entry = {"path": "/r/a.txt", "dest": "Finance", "confidence": 0.9}
    response = "[not json] " + json.dumps([entry])
    assert _parse_batch(response, {"Finance"}, {"/r/a.txt"}) is None


def test_nus_pointer_ttl_is_a_known_default_and_validates():
    config = load_config()
    assert config.section("nus_pointer")["ttl_ms"] == 12000
    assert validate_config(config)["ok"] is True
    config.raw["nus_pointer"]["ttl_ms"] = 2500
    assert validate_config(config)["ok"] is True


def test_numeric_config_validation_rejects_non_finite_values():
    for value in (math.nan, math.inf, -math.inf):
        errors = []
        _number_error(errors, "[quota] rpd", value, minimum=0)
        assert errors and "finite" in errors[0]

        quota = {"providers": {"groq": {
            "enabled": True, "verified": True, "no_card_required": True,
            "models": {"llama-test": {"rpd": value}},
        }}}
        rows, provider_errors = parse_provider_quota_rows(quota)
        assert provider_errors
        assert rows["groq"].runnable is False


def test_future_heartbeat_is_not_treated_as_awake(tmp_path):
    remote = FixtureSyncBackend(tmp_path / "remote")
    config = alive_sync.AliveSyncConfig(
        state_dir=tmp_path / "state", mac_key="a" * 32,
        from_hash_salt="salt-value", owner_e164="+254700000000")
    future = NOW + timedelta(hours=2)
    host_config = AliveConfig(
        mac_key=config.mac_key, from_hash_salt=config.from_hash_salt,
        owner_e164=config.owner_e164, state_dir=tmp_path / "host-state")
    alive_heartbeat.write_heartbeat(
        backend=remote, config=host_config, store=_StoreShim(), now=future)
    status = line_status(remote, config, now=NOW)
    assert status["awake"] is False
    assert status["reason"] == "heartbeat timestamp is in the future"


def test_journal_verify_reports_duplicate_action_ids(tmp_path):
    path = tmp_path / "journal.jsonl"
    action = {
        "v": JOURNAL_VERSION, "kind": "action", "id": "act_duplicate",
        "actor": "test", "action": "example", "correlation_id": "corr-test",
    }
    path.write_text(json.dumps(action) + "\n" + json.dumps(action) + "\n",
                    encoding="utf-8")
    report = JournalLog(path).verify()
    assert report["ok"] is False
    assert report["duplicate_action_ids"] == 1


# Reuse the exact deterministic heartbeat fixtures from test_e_alive_sync.
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)


class _StoreShim:
    def platform_blocked(self): return False
    def clock_suspect(self): return False
    def count_today(self, *a, **k): return 0
    def count_month(self, *a, **k): return 0
