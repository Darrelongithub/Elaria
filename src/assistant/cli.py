"""`assist` — the thin IPC client (§3.1, §3.9). Primary, honest interface.

Kept deliberately light (stdlib + ipc) so Hyprland binds can exec it at
~5ms. `doctor`/`cost` also work with the daemon DOWN — doctor is the
first thing you run when something breaks, so it must not depend on the
thing that might be broken (GETTING-STARTED Step 5.8).

`assist doctor` converts "I think it's set up" into facts. Since Stage A
(2026-10-20) the quota shape is read from `[quota]` in config: when the owner's
verified marker is present the real figures are printed and the old assumed
numbers are gone; without the marker the warning comes back deliberately.

Two facts still need the owner's machine:
  - Hyprland version -> Lua (0.55+) vs legacy .conf bind syntax (§3.3)
  - the exact Live model id -> `assist voice models` runs a real models.list
    and shows the voice catalogue the warm path will validate against
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import __version__
from .config import load_config, load_humour_profile
from .hypr_binds import detect as hypr_binds_detect
from .ipc import DaemonError, DaemonOutcomeUnknown, DaemonUnavailable, call

# BH-K8: total time `assist plan build` will poll a daemon build before
# concluding the plan row is stuck (e.g. daemon restarted mid-build).
_PLAN_BUILD_POLL_DEADLINE_S = 600.0
# Non-TTY dictate has no Enter to wait for. Poll the daemon's own endpointing
# state; the budget covers one Live session rotation plus the quiet window.
_DICTATE_UNTIL_QUIET_POLL_S = 0.2


def _positive_seconds(value, default: float) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return default
    return seconds if 0 < seconds < 86400 else default


def _dictate_until_quiet_budget(config, mode: str) -> float:
    settings = config.section("transcribe")
    windows = settings.get("checkin_after_s")
    raw_window = windows.get(mode, 20) if isinstance(windows, dict) else windows
    checkin_s = _positive_seconds(raw_window, 20.0)
    grace_s = _positive_seconds(settings.get("checkin_grace_s"), 8.0)
    session_cap_s = _positive_seconds(settings.get("live_session_max_s"), 540.0)
    return min(1800.0, max(60.0, session_cap_s + checkin_s + grace_s + 30.0))


def _stdin_is_tty() -> bool:
    try:
        return bool(sys.stdin and sys.stdin.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def _wait_for_dictation_endpoint(config, session_id: str | None,
                                 mode: str) -> str:
    """Wait for the daemon's mode-adaptive endpointing to end this session.

    `ptt.stop` is still the release: the CLI calls it after the capture task
    has finished so the existing result/finisher path stays exactly the same.
    A wedged daemon or a superseded session resolves the wait instead of
    hanging a keybind exec forever.
    """
    deadline = time.monotonic() + _dictate_until_quiet_budget(config, mode)
    while time.monotonic() < deadline:
        try:
            status = call(config.socket_path, "status", timeout=3.0)
        except (DaemonUnavailable, DaemonError, OSError, RuntimeError):
            return "unavailable"
        current = status.get("ptt_session_id")
        last = status.get("last_session_id", current)
        if current not in (None, session_id):
            return "superseded"         # never release another process's PTT
        if current is None and last == session_id:
            return "closed"             # W7a: holder gone — our session ended
        if current is None and last not in (None, session_id):
            return "superseded"         # replaced, and that session closed too
        if (current == session_id
                and not status.get("dictation_active", True)):
            return "closed"
        time.sleep(_DICTATE_UNTIL_QUIET_POLL_S)
    return "timeout"


# --------------------------------------------------------------------------
# doctor checks — each returns (status, label, detail); status in ok/warn/fail
# --------------------------------------------------------------------------
def _check(name: str, ok: bool, detail: str, warn_only: bool = True) -> dict:
    status = "ok" if ok else ("warn" if warn_only else "fail")
    return {"check": name, "status": status, "detail": detail}


_DEPLOYED_UNITS = ("assistant.service", "elaria-overlay.service",
                   "elaria-console.service")


def _deployment_drift_checks(repo_root: Path, home: Path, environ: dict, *,
                             sound: str = "") -> list[dict]:
    """Repo-vs-installed drift for EVERY shipped-and-copied file (BH-K26).

    The LimitCORE incident (repo unit fixed, installed copy stale) was
    checked for assistant.service only, while the overlay/console units
    and the knock sound share the same copy-on-deploy pattern and the
    Hyprland binds are appended into the compositor config. Byte-compare
    what is copied; sanity-check the quickshell path the UI units
    hardcode; check bind markers where a Hyprland config exists.
    """
    checks: list[dict] = []
    config_home = Path(environ.get("XDG_CONFIG_HOME") or home / ".config")
    unit_dirs = [config_home / "systemd" / "user",
                 home / ".config" / "systemd" / "user",
                 Path("/etc/systemd/user")]
    for unit in _DEPLOYED_UNITS:
        primary = unit == "assistant.service"
        name = "systemd unit" if primary else f"systemd unit ({unit})"
        repo_unit = repo_root / "systemd" / unit
        installed = next((d / unit for d in unit_dirs if (d / unit).exists()),
                         None)
        try:
            if repo_unit.exists() and installed is not None:
                repo_text = repo_unit.read_text()
                installed_text = installed.read_text()
                if repo_text != installed_text:
                    detail = f"installed unit {installed} differs from repo {repo_unit}"
                    if primary:
                        repo_core = "LimitCORE=0" in repo_text
                        inst_core = "LimitCORE=0" in installed_text
                        if repo_core != inst_core:
                            detail += (
                                f" — LimitCORE drift (repo={'0' if repo_core else 'missing'} "
                                f"vs installed={'0' if inst_core else 'missing'}); "
                                f"copy repo unit: cp {repo_unit} {installed} "
                                "&& systemctl --user daemon-reload")
                    else:
                        detail += (f"; copy repo unit: cp {repo_unit} {installed} "
                                   "&& systemctl --user daemon-reload")
                    checks.append(_check(name, False, detail))
                else:
                    checks.append(_check(
                        name, True,
                        f"installed {installed} matches repo {repo_unit}"))
                if not primary:
                    m = re.search(r"quickshell\s+-p\s+(\S+)", installed_text)
                    if m:
                        qpath = Path(m.group(1).replace("%h", str(home)))
                        ok = qpath.is_dir()
                        checks.append(_check(
                            f"quickshell path ({unit})", ok,
                            f"{installed} runs quickshell -p {qpath} — "
                            + ("present" if ok else
                               "MISSING: the unit hardcodes the checkout path; "
                               "edit ExecStart to this repo's ui/ location")))
            elif repo_unit.exists():
                checks.append(_check(
                    name, True,
                    f"no installed unit at {unit_dirs[0] / unit} — repo "
                    f"{repo_unit} is source of truth (copy on deploy)",
                    warn_only=True))
            else:
                checks.append(_check(
                    name, True,
                    f"repo unit {repo_unit} not found — skip drift check",
                    warn_only=True))
        except Exception as exc:
            checks.append(_check(name, True, f"drift check skipped: {exc}",
                                 warn_only=True))

    # Knock sound: the configured copy shadows the repo asset when present.
    repo_sound = repo_root / "ui" / "sounds" / "knock.wav"
    if sound and repo_sound.exists():
        installed_sound = Path(str(sound).replace("~", str(home), 1)) \
            if str(sound).startswith("~") else Path(sound)
        try:
            if not installed_sound.exists():
                checks.append(_check(
                    "knock sound", True,
                    f"{installed_sound} not installed — repo fallback "
                    f"{repo_sound} in use"))
            elif installed_sound.read_bytes() == repo_sound.read_bytes():
                checks.append(_check(
                    "knock sound", True,
                    f"installed {installed_sound} matches repo {repo_sound}"))
            else:
                checks.append(_check(
                    "knock sound", False,
                    f"installed {installed_sound} differs from repo "
                    f"{repo_sound} — the installed copy shadows the "
                    "repo asset; refresh it or own the difference"))
        except OSError as exc:
            checks.append(_check("knock sound", True,
                                 f"sound check skipped: {exc}", warn_only=True))

    # Hyprland binds are appended, not copied: check load-bearing markers.
    # Hyprland reads the Lua file when both exist, so it is the one checked.
    # Escape-to-cancel is not required: bound globally it takes Escape from every app.
    for hypr_cfg in (config_home / "hypr" / "hyprland.lua",
                     config_home / "hypr" / "hyprland.conf"):
        if hypr_cfg.exists():
            try:
                text = hypr_cfg.read_text()
            except OSError:
                break
            missing = [m for m in ("assist ptt start", "assist ptt stop",
                                   "assist halt")
                       if m not in text]
            checks.append(_check(
                "hyprland binds", not missing,
                (f"{hypr_cfg} carries the Tiema binds" if not missing else
                 f"{hypr_cfg} is missing bind(s) for: {', '.join(missing)} — "
                 "append the emitted snippet for your syntax "
                 "(ui/hyprland/elaria-binds.lua is the Lua-first one; "
                 "`assist doctor` prints which format this compositor reads)")))
            break
    return checks


def hyprland_info(runner=subprocess.run) -> dict:
    """`hyprctl version` -> config-syntax verdict + the emitted bind snippet.

    Detection lives in `hypr_binds` (one parser, Lua-first — see the owner
    ruling 2026-11-15 in that module). The `emit` field is the exact text an
    installer should append: legacy `bind = ...` syntax silently does nothing on
    Hyprland 0.57, which reads only `hl.bind`.
    """
    from .hypr_binds import emit_binds

    info = hypr_binds_detect(runner=runner)
    info["emit"] = emit_binds(info.get("syntax", "lua"))
    info["syntax"] = ("lua (hl.bind)" if info.get("syntax") == "lua"
                      else "legacy .conf (bind/bindr)")
    return info


def run_doctor(config) -> dict:
    checks: list[dict] = []
    checks.append(_check(
        "python", sys.version_info >= (3, 11),
        f"{platform.python_version()} ({sys.executable}) — supported >=3.11; Fedora 44 owner uses 3.14"))
    checks.append(_check(
        "config file", config.config_found,
        f"{config.config_path} {'found' if config.config_found else 'absent — running on defaults; copy config.toml.example'}"))
    # Key: presence + permissions only. The value is NEVER printed (Step 1).
    if config.api_key_present:
        detail = f"present via {config.api_key_source}"
        if config.api_key_file_mode is not None:
            detail += f", gemini.env mode {oct(config.api_key_file_mode)}"
            if config.api_key_file_mode & 0o077:
                detail += " — TOO OPEN: chmod 600 (mentors never get credentials, §12.9)"
        checks.append(_check("api key", not (config.api_key_file_mode or 0) & 0o077, detail))
    else:
        checks.append(_check(
            "api key", False,
            "absent — GEMINI_MODE=mock, zero network (by design, §12.9). "
            "Owner only: create ~/.config/assistant/gemini.env (0600), one project, one key (§12.8)"))
    checks.append(_check(
        "gemini mode", True,
        f"{config.gemini_mode} (source: {config.gemini_mode_source})"))

    # Quota shape — read from config, never re-invented (Step 0, 2026-10-20).
    # Once the owner's verified numbers are in [quota], the old assumed figures
    # must not be printed again: crying wolf after verification trains the user
    # to ignore the check.
    from .config import quota_is_verified, quota_rows, validate_config

    schema = validate_config(config)
    checks.append(_check(
        "config schema", schema["ok"], schema["detail"],
        warn_only=not schema["errors"]))

    quota = config.section("quota")
    if quota_is_verified(quota):
        rows = quota_rows(quota)
        def _fmt(row: dict) -> str:
            rpm = ("unlimited" if row["unlimited_rpm"] else
                   f"{row['rpm']} RPM" if row.get("rpm") not in (None, "")
                   else "RPM n/a")
            tpm = (f"{int(row['tpm']):,} TPM" if row.get("tpm") not in (None, "")
                   else "TPM n/a")
            rpd = ("unlimited" if row["unlimited_rpd"] else
                   f"{row['rpd']} RPD" if row.get("rpd") not in (None, "")
                   else "RPD n/a")
            return f"{row['model']}: {rpm} / {tpm} / {rpd}"
        checks.append(_check(
            "quota shape", True,
            f"VERIFIED {quota.get('verified_at', '')} ({quota.get('verified_source', 'owner')}): "
            + " · ".join(_fmt(row) for row in rows)
            + " — read from [quota] in config; no assumed figures printed"))
    else:
        checks.append(_check(
            "quota shape", False,
            "ASSUMED, UNVERIFIED: no verified numbers in [quota] — run the Step 0 "
            "check at aistudio.google.com/rate-limit on YOUR account, then set "
            "[quota] verified = true with rpm/tpm/rpd per model. Until then these "
            "figures are guesses and treated as such."))
    voice_model = config.voice_model()
    # Scene-2 closure (2026-10-26): `assist voice models` records a live
    # verification stamp (state_dir/voice-models-verified.json). When present,
    # the "model ids unverified" WARN downgrades to a pass citing it.
    verification = None
    try:
        stamp_path = config.state_dir / "voice-models-verified.json"
        if stamp_path.is_file():
            import json as _json
            verification = _json.loads(stamp_path.read_text(encoding="utf-8"))
    except Exception:
        verification = None
    if verification:
        checks.append(_check(
            "model ids", True,
            "configured: " + ", ".join(sorted({
                config.model_for_role(r) for r in
                ("default", "organise", "cleanup", "chat", "transcribe_live",
                 "transcribe_batch", "voice")}))
            + f" · voice route: {voice_model} (Live native audio)"
            + f" — verified live {verification.get('verified_at')} via "
              "`assist voice models`: configured_missing="
            + str(verification.get("configured_missing") or [])
            + f", {verification.get('models_count')} models listed"
            + (" (listing ≠ callability — retired ids may still list)"
               if verification else "")))
    else:
        checks.append(_check(
            "model ids", False,
            "configured: " + ", ".join(sorted({
                config.model_for_role(r) for r in
                ("default", "organise", "cleanup", "chat", "transcribe_live",
                 "transcribe_batch", "voice")}))
            + f" · voice route: {voice_model} (Live native audio)"
            + " — unverified until a live models.list (names churn, §11.3); "
              "run `assist voice models` on the owner's machine"))
    # Stage A: Flare is a LIVE voice. A TTS-preview model in this key is the
    # exact configuration that produced "Voice name Flare is not supported".
    checks.append(_check(
        "voice model", "tts" not in voice_model.lower() and "live" in voice_model.lower(),
        (f"{voice_model} — a Live model routes Flare through native audio"
         if "live" in voice_model.lower() and "tts" not in voice_model.lower() else
         f"{voice_model} is NOT a Live native-audio model. Flare is a Live voice; "
         "set [gemini] gemini_voice_model to a Live model (default "
         "gemini-3.8-live). A TTS-preview model rejects Flare with 'Voice name "
         "Flare is not supported'."),
        warn_only=False))

    # §4.1 model registry + forbidden-ID scan (Phase 0 pin fix, owner decision
    # 2026-10-25): a forbidden id that is CONFIGURED (on its way to being
    # invoked) is a hard FAIL; guard constants, catalogue history and prose
    # mentions are never scanned here — the scan list names the enemy to
    # reject it. An id outside the pinned registry is a DEFECT: reported,
    # never silently accepted.
    from .model_registry import registry_report

    reg = registry_report(config)
    if reg["forbidden"]:
        checks.append(_check(
            "forbidden model ids", False,
            "FORBIDDEN ID CONFIGURED: "
            + "; ".join(f"[{f['section']}] {f['key']} = {f['id']}"
                        for f in reg["forbidden"])
            + " — retired or rejected model (§4.1); replace with the pinned "
              "ids from src/assistant/model_registry.py (audit: "
              "docs/phase-reports/2026-10-25-phase0-model-id-audit.md)",
            warn_only=False))
    else:
        checks.append(_check(
            "forbidden model ids", True,
            "none configured — every string in the config file was scanned "
            "(the guard constants and test fixtures are exempt by design)"))
    drift = ([f"[{f['section']}] {f['key']} = {f['id']}"
              for f in reg["unregistered"]]
             + [f"[gemini] escalation_ladder = {m}"
                for m in reg["ladder_unregistered"]])
    if drift:
        checks.append(_check(
            "model registry", False,
            "DEFECT — not in the §4.1 pinned registry: " + "; ".join(drift)
            + " — aliases (-latest) are only for non-identity chat "
              "experimentation; pin the id (§4.1)"))
    else:
        checks.append(_check(
            "model registry", True,
            "every configured id is in the §4.1 pinned registry "
            "(pinned ids live in src/assistant/model_registry.py)"))
    # M-3 role-pin assert (mini order M, 2026-10-31): a registered id in a
    # WRONG role is its own defect class — the W1 file-leg stump ran on this
    # exact gap (files route configured at a chat model). Named by key, with
    # the pinned value the key should carry.
    role_drift = reg.get("role_drift") or []
    if role_drift:
        checks.append(_check(
            "registry role pins", False,
            "DEFECT — configured for the wrong role: "
            + "; ".join(f"[gemini] {d['key']} = {d['configured']} "
                        f"(pinned to {d['pinned']} for role {d['role']})"
                        for d in role_drift)
            + " — set the key to its pinned id or remove the line (an "
              "unset key resolves to the registry pin). The files route "
              "pointed at a chat model is the W1 <noise> stump's named "
              "suspect.",
            warn_only=False))
    else:
        checks.append(_check(
            "registry role pins", True,
            "every configured model_<role> key names its own role's pinned id "
            "(unset keys resolve to the registry pin)"))

    hypr = hyprland_info()
    checks.append(_check(
        "hyprland", hypr["present"],
        f"{hypr.get('version', '')} {hypr.get('syntax', '')} {hypr.get('detail', '')}".strip()))
    instance = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    socket2 = Path(runtime) / "hypr" / instance / ".socket2.sock" if instance and runtime else None
    checks.append(_check(
        "hyprland event socket", bool(socket2 and socket2.exists()),
        str(socket2) if socket2 else "HYPRLAND_INSTANCE_SIGNATURE unset (not in a Hyprland session)"))

    for tool, package in (("pw-record", "pipewire-utils"), ("wpctl", "wireplumber"),
                          ("wl-copy", "wl-clipboard"), ("notify-send", "libnotify"),
                          ("uv", "uv")):
        checks.append(_check(f"tool: {tool}", shutil.which(tool) is not None,
                             f"{shutil.which(tool) or 'missing'} — Fedora: sudo dnf install {package}"))

    from .capture import list_nodes
    nodes = list_nodes()
    checks.append(_check(
        "pipewire nodes", bool(nodes.get("available")),
        ("sources: " + ", ".join(n["display_name"] for n in
         nodes.get("nodes", {}).get("Sources", [])) if nodes.get("available")
         else nodes.get("reason", "unavailable"))
        + " · capture source=config 'mic' (§10.1 open; mic-first is the blueprint recommendation)"))

    # BUG 6: a LIVE level check — record ~1 s from the configured/default mic
    # and report bytes + peak. "The mic should work" becomes facts; a silent
    # node is named here instead of discovered as a null transcript later.
    from .capture import live_level_check

    mic_target = (config.section("capture").get("mic_target")
                  or config.section("meeting").get("mic_target") or None)
    # F17 (owner ruling 2026-11-15): an unnamed node is refused on EVERY
    # machine, so doctor must not measure one the daemon would never open —
    # probing the default source would be the same wrong-mic habit wearing a
    # diagnostic costume. With no node the answer is the refusal itself.
    start_pop_ms = int(config.section("capture").get("start_pop_ms", 100))
    level = (live_level_check(mic_target, seconds=1.2, skip_ms=start_pop_ms)
             if mic_target else
             {"available": False, "target": None,
              "reason": "no capture node configured — capture is refused "
                        "(F17); set [capture] mic_target to the node the "
                        "doctor reports (wpctl status + wpctl inspect)"})
    if level.get("available"):
        level_detail = (
            f"node={level.get('target')} · {level.get('bytes', 0)} bytes "
            f"({level.get('seconds', 0)}s) · "
            f"peak full {level.get('peak_full', level.get('peak'))} · "
            f"peak steady {level.get('peak_steady')} "
            f"(first {level.get('start_pop_ms')} ms excluded) · "
            f"rms {level.get('rms')}"
            + (" — SIGNAL present (speak now: peak should move)"
               if level.get("signal") else
               " — digital silence: wrong node? `wpctl status`, then set "
               "[capture] mic_target (node.name, not object.id)"))
    else:
        level_detail = f"node={level.get('target')}: {level.get('reason')}"
    checks.append(_check(
        "mic level",
        bool(level.get("available") and level.get("bytes", 0) > 0),
        level_detail))

    # §4.2 capture policy: Mic1 is the working microphone; Mic2 is silent and
    # must never be the default. The node is matched by node.name.
    mic_pin = str(config.section("capture").get("mic_target")
                   or config.section("meeting").get("mic_target") or "").strip()
    mic2_named = "mic2" in mic_pin.lower().replace(" ", "")
    checks.append(_check(
        "capture node (Mic1)",
        bool(mic_pin) and not mic2_named,
        ("MIC2 CONFIGURED — Mic2 is silent; set [capture] mic_target to the "
         "Mic1 node.name (wpctl status + wpctl inspect)" if mic2_named else
         (f"mic_target={mic_pin!r} (matched by node.name)"
          if mic_pin else
          "mic_target empty — capture is REFUSED on every machine (F17, "
          "owner ruling 2026-11-15); pin node.name Mic1 explicitly "
          "([capture] mic_target) so a silent node can never become the "
          "default"))))

    # §4.8: the quickshell binary (the console/overlay are quickshell panels).
    checks.append(_check(
        "quickshell", shutil.which("quickshell") is not None,
        f"{shutil.which('quickshell') or 'missing'} — Fedora package "
        "quickshell 0.2.1 (frozen snapshot; do NOT upgrade — it links Qt "
        "private APIs)"))

    # §4.4 unit hardening, assertable: the SHIPPED units must carry the
    # values the wiring spec names (the drift checks above compare the
    # installed copies against these).
    repo_root = Path(__file__).resolve().parents[2]
    want_assistant = {
        "Restart": "on-failure", "RestartSec": "5",
        "StartLimitIntervalSec": "60", "StartLimitBurst": "3",
        "StandardOutput": "journal",
    }
    for unit_name, want in (("assistant.service", want_assistant),
                            ("elaria-console.service", want_assistant)):
        unit_path = repo_root / "systemd" / unit_name
        try:
            unit_text = unit_path.read_text() if unit_path.exists() else ""
        except OSError:
            unit_text = ""
        missing = [f"{k}={v}" for k, v in want.items()
                   if not re.search(rf"^{k}\s*=\s*{re.escape(v)}\s*$",
                                    unit_text, re.MULTILINE)]
        after_ok = ("After=network-online.target pipewire.service" in unit_text
                    if unit_name == "assistant.service" else True)
        hard_ok = not missing and after_ok
        checks.append(_check(
            f"unit hardening ({unit_name})", hard_ok,
            (f"{unit_path} carries §4.4 hardening"
             if hard_ok else
             f"{unit_path} missing: {', '.join(missing)}"
             + ("" if after_ok else
                "; After=network-online.target pipewire.service absent"))
            if unit_text else f"{unit_path} not found"))

    # Wake-knock package §4: "crash leaves nothing" must be CHECKABLE.
    from .wake_guard import crash_safety_report

    crash = crash_safety_report()
    checks.append(_check(
        "hotword crash safety",
        bool(crash.get("limit_core") and crash.get("madv_dontdump")),
        f"LimitCORE={'0' if crash.get('limit_core') else 'not set in unit'} · "
        f"MADV_DONTDUMP={'yes' if crash.get('madv_dontdump') else 'no'} · "
        f"runtime core limit={crash.get('limit_core_runtime')} "
        "(both must hold on the always-on path: no core dumps, RAM buffers "
        "dump-exempt)"))

    # BUG 6 follow-up + BH-K26: stale deployed copies (LimitCORE lesson),
    # generalized to every shipped-and-copied file.
    import os as _os
    from pathlib import Path as _P

    checks.extend(_deployment_drift_checks(
        _P(__file__).resolve().parents[2], _P.home(), dict(_os.environ),
        sound=str(config.section("initiative").get("sound", "") or "")))
    from .wake_guard import KeywordModelUnavailable, OnnxKeywordModel, OpenWakeWordModel

    hotword = config.section("hotword")
    keyword_model = hotword.get("keyword_model") or ""
    melspec_model = str(hotword.get("keyword_melspec_model") or "").strip()
    embedding_model = str(hotword.get("keyword_embedding_model") or "").strip()
    try:
        if melspec_model or embedding_model:
            # Lane J: the 3-model openWakeWord pipeline is the arming path when
            # the feature models are configured; report the path actually used.
            OpenWakeWordModel.load(keyword_model, melspec_model, embedding_model)
            checks.append(_check(
                "hotword keyword model", True,
                f"armed-ready: openWakeWord pipeline — head {keyword_model!r}, "
                f"melspec {melspec_model!r}, embedding {embedding_model!r}; "
                "a hit still grants nothing until ECAPA verifies the command "
                "window"))
        else:
            OnnxKeywordModel.load(keyword_model)
            checks.append(_check(
                "hotword keyword model", True,
                f"armed-ready: {keyword_model} — acoustic path needs this real "
                ".onnx model; there is no energy fallback"))
    except KeywordModelUnavailable as exc:
        checks.append(_check(
            "hotword keyword model", False,
            f"{exc} — wake word paused; push-to-talk and dictation remain available. "
            "Optional setup: `uv sync --extra voice` and a real .onnx model "
            "(training plan: docs/hotword-training-plan.md)", warn_only=True))

    # Phase 7: language pinning + code-switch guard state (§12.4/§12.5).
    from .asr import code_switching_enabled, configured_languages
    from .cleanup import SW_MARKERS, load_extra_markers

    languages = configured_languages(config)
    codeswitch = code_switching_enabled(config)
    marker_count = len(SW_MARKERS | load_extra_markers(config))
    if "sw" in languages and codeswitch:
        lang_detail = (f"pinned: {languages} — code-switching guards ARMED "
                       f"({marker_count} Swahili markers, ≥50% retention gate; "
                       "bilingual batch prompt; Kiswahili intent ladder)")
    elif "sw" in languages:
        lang_detail = ("pinned: " + str(languages) + " — 'sw' present but "
                       "preserve_code_switching=false: batch prompt stays "
                       "primary-only; set it true for bilingual dictation")
    else:
        lang_detail = (f"pinned: {languages} (English first, §9). Phase 7 flip: "
                       "languages=[\"sw\",\"en\"] + preserve_code_switching=true — "
                       "guards are built and dormant until then")
    checks.append(_check("languages", True, lang_detail))

    # Phase 8: connectivity posture, ONE local voice, offline ASR + queue.
    # Doctor reads persisted preference but does not force a health probe.
    from .asr import local_asr_status
    from .modes import ModeManager
    from .store import Store as _DoctorStore
    from .tts import SpeechService

    doctor_store = _DoctorStore(config.db_path)
    try:
        connectivity = ModeManager(config, doctor_store).status(refresh=False)
        voice = SpeechService(config, doctor_store).status()
        queue_counts = doctor_store.cloud_job_counts()
        # §4.8: quota counters on the doctor surface — today's real ledger
        # spend against the configured caps, never a guess.
        from .cost import day_start_iso as _day_start

        day = _day_start()
        quota_counts = {
            "user_turn": doctor_store.user_turn_calls_since(day),
            "housekeeping": doctor_store.housekeeping_calls_since(day),
            "all": doctor_store.calls_since(day),
            "by_purpose": doctor_store.calls_by_purpose_since(day),
        }
    finally:
        doctor_store.close()
    checks.append(_check(
        "quota counters", True,
        f"today: {quota_counts['user_turn']} user-turn call(s), "
        f"{quota_counts['housekeeping']} housekeeping, "
        f"{quota_counts['all']} total on the ledger"
        + (f"; by purpose: {quota_counts['by_purpose']}"
           if quota_counts["by_purpose"] else "")
        + " — soft cap "
        f"{config.section('quota').get('max_requests_per_day', 1200)}/day, "
        "per-model RPD enforced locally ([quota.models.*])"))
    checks.append(_check(
        "connectivity mode", True,
        f"preference={connectivity.preference}, effective={connectivity.effective_mode} "
        f"— {connectivity.reason}; switch with `assist mode offline|online|auto`"))
    identity = voice.get("voice_identity", {})
    acks = voice.get("ack_cache", {})
    # A voice that is not the canonical one is a FAILURE, not a footnote: she stays
    # silent rather than speak in it, so the doctor says so loudly (VB-4).
    voice_ok = bool(voice["available"]) and bool(identity.get("allowed", True))
    voice_detail = (
        (f"VOICE IDENTITY REFUSED — {identity.get('reason')} "
         f"(configured={identity.get('configured')}, canonical={identity.get('canonical')})\n"
         if not voice_ok else "")
        + f"{voice['voice_mode'].replace('-', ' ')} — backend={voice['backend']}, "
          f"voice={voice['voice_id']}, cached acks={voice['cached_acks'] or 'none'}: "
          f"{voice['reason']}. "
          + ("" if voice_ok else "SILENT until that is fixed — nothing is spoken.\n")
          + f"acks: {acks.get('reason', 'unknown')}\n"
          + ("legacy `tts.selected_voice` row is IGNORED while online: [gemini] voice is "
             "the only voice that speaks (the stored row describes the dormant local "
             "path)\n" if voice.get("legacy_selection_ignored_online") else ""))
    checks.append(_check(
        # A refused voice identity is a FAIL, not a warning: she is silent until
        # it is fixed, so it has to read like one (§12.9 icons).
        "voice routing", voice_ok, voice_detail + " " + (
        f"One-voice rule DEFERRED, not cancelled: {voice.get('gemini_voice')} via Gemini "
        f"native audio is the only voice; offline: {voice.get('offline_output')}; a cloud "
        f"failure is reported silence, never local audio. Local voice dormant - "
        f"{voice.get('dormant_local_voice', {}).get('enable_with', '')} to un-dormant; "
        f"endgame switch: {voice.get('switch_back')}"),
        warn_only=bool(voice["available"]) and bool(identity.get("allowed", True))))
    checks.append(_running_code_check(config))
    # VB-10: a player or recorder that outlived its daemon holds the sink and the
    # microphone, and the symptom is "the hotkey does nothing". Name the pids.
    from .proc import audio_child_names, orphaned_audio_children

    names = audio_child_names(config)
    orphans = orphaned_audio_children(names=names)
    checks.append(_check(
        "orphaned audio", not orphans,
        ("none — no audio process is parentless" if not orphans else
         "LEAKED CHILDREN: " + ", ".join(f"{o['name']}({o['pid']}) {o['cmdline'][:60]}"
                                        for o in orphans)
         + " — run `assist voice cleanup` (or restart the unit) to release the mic"),
        warn_only=False))
    offline_asr = local_asr_status(config)
    checks.append(_check(
        "offline ASR", offline_asr["available"],
        f"engine={offline_asr['engine']}, model={offline_asr['model']} — "
        f"{offline_asr['reason']}; {offline_asr['supported_note']}"))
    checks.append(_check(
        "cloud queue", True,
        f"durable SQLite queue counts={queue_counts or 'empty'}; external actions stay approval-gated"))

    profile_path = config.humour_profile_path()
    profile = load_humour_profile(config)
    spoken = profile.get("spoken_delivery", {})
    checks.append(_check(
        "humour profile", profile_path is not None,
        (f"{profile_path} — voiceprint consistency {spoken.get('voiceprint_consistency')}, "
         f"negative corpus {spoken.get('false_trigger_corpus_hours')}h (measured baseline, §13.10)"
         if profile_path else "humour.toml not found — governor falls back to restraint")))
    from .voicetest import voiceprint_health, voiceprint_path

    # VB-9: a biometric template gets a real inspection, not `exists()`. Absent is
    # a warning (enrolment is the user's call); present-but-wrong is a FAILURE —
    # `load_voiceprint` would otherwise raise mid-sentence and the user would have
    # no idea the file had been broken for weeks.
    voice_test_cfg = config.section("voice_test")
    health = voiceprint_health(
        voiceprint_path(config),
        expected_dimension=voice_test_cfg.get("embedding_dim"),
        expected_model=voice_test_cfg.get("embedding_model"))
    checks.append(_check(
        "voiceprint.json", health["state"] != "absent" and health["ok"],
        (f"{health['path']}: {health['detail']}; template stays out of git (§13.10)"
         if health["state"] == "absent" else
         (f"{health['detail']}. Fix: `assist-voice-test enroll` rebuilds it and writes "
          f"0600; nothing scores against a template it cannot read."
          if not health["ok"] else
          f"{health['detail']} — parseable, dimension agrees with [voice_test] "
          f"embedding_dim, mode 0600")),
        warn_only=health["ok"]))

    try:
        status = call(config.socket_path, "status", timeout=2.0)
        daemon_detail = f"running, mode={status.get('mode')}, uptime={status.get('uptime_s')}s"
        daemon_ok = True
        # J5: both peaks and the dropout count, from the last session that
        # actually ran. "not measured yet" is a real answer; a fabricated 0.0
        # would read as a silent room.
        diag = status.get("capture_diag") or {}
        if diag:
            limiter = diag.get("limiter") or {}
            # 2026-11-15: peak is SPLIT. A start transient at full scale
            # survives node mute, so "peak 1.0" alone proved nothing about the
            # voice — the steady reading is the one a diagnosis may use.
            checks.append(_check(
                "capture levels", True,
                f"peak full {diag.get('peak_full', diag.get('raw_peak'))} · "
                f"peak steady {diag.get('peak_steady')} "
                f"(first {diag.get('start_pop_ms')} ms excluded) · "
                f"start transients {diag.get('start_transient', {}).get('transients', 0)} · "
                f"processed peak {diag.get('processed_peak', limiter.get('processed_peak'))} · "
                f"limited samples {limiter.get('limited_samples', 0)} · "
                f"xruns/dropouts {diag.get('xruns', 0)} · "
                f"node {diag.get('node')} (the limiter mitigates, it never "
                f"conceals: full and steady peaks are both kept)"))
        else:
            checks.append(_check(
                "capture levels", True,
                "no session measured yet — one `assist ptt start` fills this; "
                "raw and processed peaks are journalled as capture.levels"))
    except DaemonUnavailable as exc:
        daemon_detail, daemon_ok = f"down ({exc})", False
    except DaemonError as exc:
        daemon_detail, daemon_ok = f"answering but 'status' errored ({exc})", False
    checks.append(_check("daemon", daemon_ok, daemon_detail))

    blockers = [c for c in checks if c["status"] == "fail"]
    return {"checks": checks, "blockers": len(blockers),
            "summary": f"{sum(c['status'] == 'ok' for c in checks)}/{len(checks)} ok, "
                       f"{sum(c['status'] == 'warn' for c in checks)} warning(s)"
                       + (f", {sum(c['status'] == 'fail' for c in checks)} FAILURE(S)"
                          if any(c["status"] == "fail" for c in checks) else "")}


def _print_doctor(report: dict) -> None:
    icons = {"ok": " OK ", "warn": "WARN", "fail": "FAIL"}
    for check in report["checks"]:
        print(f"[{icons[check['status']]}] {check['check']}: {check['detail']}")
    print(f"\n{report['summary']}. Paste this output into every bug report (§12.9).")


# --------------------------------------------------------------------------
def _local_store(config):
    from .store import Store
    return Store(config.db_path)


def _memory_command(args, config) -> int:
    from .embeddings import backfill_embeddings, make_embedder
    from .memory import Memory

    def local():
        store = _local_store(config)
        return store, Memory(store, make_embedder(config))

    if args.command == "remember":
        try:
            out = call(config.socket_path, "memory.remember",
                       {"text": args.text, "kind": args.kind}, timeout=10.0)
        except DaemonUnavailable:
            store, memory = local()
            out = {"fact_id": memory.remember(args.text, kind=args.kind)}
            store.close()
        print(f"Remembered as fact #{out['fact_id']} (stated). Inspect: assist memory")
        return 0
    if args.command == "memory":
        try:
            facts = call(config.socket_path, "memory.list",
                         {"kind": args.kind} if args.kind else {}, timeout=10.0)["facts"]
        except DaemonUnavailable:
            store, memory = local()
            facts = memory.beliefs(args.kind)
            store.close()
        for fact in facts:
            tag = f"{fact['source']}" + (f", conf {fact['confidence']}" if fact["source"] == "inferred" else "")
            print(f"#{fact['id']} [{fact['kind']}/{tag}] {fact['text']}"
                  + (f"  (evidence: {fact['evidence']})" if fact.get("evidence") else ""))
        print(f"{len(facts)} active fact(s). Delete any: assist forget <id-or-topic>")
        return 0
    if args.command == "forget":
        try:
            out = call(config.socket_path, "memory.forget",
                       {"topic": args.topic}, timeout=10.0)
        except DaemonUnavailable:
            store, memory = local()
            out = {"forgotten": memory.forget(args.topic)}
            store.close()
        print(_forget_message(args.topic, int(out["forgotten"])))
        return 0
    # embed
    try:
        out = call(config.socket_path, "embed.run", timeout=600.0)
    except DaemonUnavailable:
        store = _local_store(config)
        embedder = make_embedder(config)
        out = {"embedded": backfill_embeddings(store, embedder), "embedder": embedder.name}
        store.close()
    print(f"Embedded {out['embedded']} chunk(s) with {out['embedder']} (local, no quota).")
    return 0


#: Each starts with her name, so the same recordings also test the name.
ENROLL_LINES = (
    "Tiema, what have I been working on this week?",
    "Tiema, open my downloads folder and turn the volume down.",
    "Tiema, remind me to call home tomorrow at six in the evening.",
    "Tiema, tell me something interesting about the planet Jupiter.",
    "Tiema, find my notes and read me the first part, please.",
)


def _record_pcm(config, seconds: float) -> bytes:
    """Microphone audio in memory; nothing touches the disk."""
    import subprocess

    from .capture import pw_record_pcm_stream_command

    want = int(seconds * 16000) * 2
    proc = subprocess.Popen(
        pw_record_pcm_stream_command(config.section("capture").get("mic_target") or None),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    stop = threading.Timer(seconds + 3, proc.kill)      # a dead mic never fills the read
    stop.start()
    try:
        return proc.stdout.read(want)
    finally:
        stop.cancel()
        proc.kill()
        proc.wait()


def _hotword_enroll(config, record=None, ask=None) -> int:
    record, ask = record or _record_pcm, ask or input
    from .voiceprint import EcapaCommandScorer, enroll_owner
    from .voicetest import _write_voiceprint_atomic
    from .wake_guard import KeywordModelUnavailable, OpenWakeWordModel, speech_seconds

    hotword = config.section("hotword")
    try:
        model = OpenWakeWordModel.load(
            hotword.get("keyword_model"), hotword.get("keyword_melspec_model"),
            hotword.get("keyword_embedding_model"), hotword.get("keyword_model_also"))
    except KeywordModelUnavailable as exc:
        model = None
        print(f"Your voice can still be learned, but not her name: {exc}")
    print("Five sentences, six seconds each. Press Enter, then read the line aloud.\n"
          "The recordings stay in memory and are thrown away; only a voiceprint is kept.")
    clips, heard = [], 0
    for line in ENROLL_LINES:
        for _ in range(3):
            ask(f"\n  {line}\n[Enter] ")
            try:
                pcm = record(config, 6.0)
            except OSError as exc:
                print(f"The microphone can't be opened: {exc}", file=sys.stderr)
                return 1
            if speech_seconds(pcm) >= 1.5:
                break
            print("I barely heard that. Once more, a little louder.")
        else:
            print("The microphone isn't picking you up. Nothing was saved.", file=sys.stderr)
            return 1
        clips.append(pcm)
        if model is not None:
            step = 32000 // 10          # her name in any second of it
            heard += any(model.score_window(pcm[at:at + 32000]) >= float(
                             hotword.get("keyword_threshold", 0.5))
                         for at in range(0, max(1, len(pcm) - 32000), step))
    try:
        made = enroll_owner(clips, EcapaCommandScorer("onnx"))
    except ValueError as exc:
        print(f"Nothing was saved: {exc}", file=sys.stderr)
        return 1
    out = Path(hotword.get("ecapa_reference")
               or config.data_dir / "persona" / "voiceprint-wake.json").expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    _write_voiceprint_atomic(out, json.dumps(made).encode())
    high = float(hotword.get("ecapa_high", 0.75))
    passed = sum(score >= high for score in made["scores"])
    print(f"\nSaved. Your voice passes {passed} of {len(clips)} times"
          + (f"; I caught my name {heard} of {len(clips)} times." if model else "."))
    wanted = {"ecapa_cmd": "onnx", "ecapa_reference": str(out),
              "ecapa_high": min(high, made["pass_mark"])}
    missing = [f"{key} = {json.dumps(value)}" for key, value in wanted.items()
               if hotword.get(key) != value]
    if missing:
        print("Put these under [hotword] in your config, then restart her:\n  "
              + "\n  ".join(missing))
    print("Start listening with: assist hotword start")
    return 0


def _hotword_learn(config, record=None, ask=None, takes: int = 20) -> int:
    """Real recordings of her name: what the detector was never taught from."""
    import wave

    from .capture import frame_rms
    from .denoise import Denoiser

    record, ask = record or _record_pcm, ask or input
    folder = Path(config.data_dir) / "persona" / "tiema-takes"
    print(f"{takes} times: say \"Tiema\" once after each GO, the way you'd call her.\n"
          "Change it up: near, far, quiet, loud, tired. Leave the usual noise on.\n"
          f"The recordings stay on this laptop, in {folder}.")
    ask("[Enter] to start ")
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    kept = 0
    for number in range(1, takes + 1):
        print(f"  {number:2}/{takes}  GO", end="", flush=True)
        try:
            pcm = record(config, 2.2)
        except OSError as exc:
            print(f"\nThe microphone can't be opened: {exc}", file=sys.stderr)
            return 1
        cleaner, voiced = Denoiser(), 0
        for at in range(0, len(pcm) - 959, 960):
            voiced += frame_rms(cleaner.feed(pcm[at:at + 960])) >= 0.004
        if voiced * 0.03 < 0.2:
            print("   didn't hear you")
            continue
        path = folder / f"{time.strftime('%Y%m%d-%H%M%S')}-{number:02}.wav"
        with wave.open(str(path), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(16000)
            out.writeframes(pcm)
        path.chmod(0o600)
        kept += 1
        print("   ok")
    print(f"\nKept {kept}. The name detector still has to be retrained on them.")
    return 0 if kept else 1


def _hotword_command(args, config) -> int:
    """Wake-knock package: status / arm / disarm / clip purge."""
    action = args.hotword_action
    if action == "enroll":
        return _hotword_enroll(config)
    if action == "learn":
        return _hotword_learn(config)
    params: dict = {}
    if action == "start" and getattr(args, "unsafe_energy_test", False):
        params["unsafe_energy_test"] = True
    method = {"status": "hotword.status", "start": "hotword.start",
              "stop": "hotword.stop", "purge": "hotword.purge"}[action]
    try:
        out = call(config.socket_path, method, params, timeout=30.0)
        print(json.dumps(out, indent=2))
        return 0
    except DaemonUnavailable as exc:
        # BH-K12: only "unreachable" lands here now — a daemon refusal is
        # DaemonError and surfaces via main as an exit-2 refusal.
        text = str(exc)
        if action == "status":
            from .wake_guard import crash_safety_report

            out = {"hotword": {"armed": False, "state": "daemon_down",
                               "crash_safety": crash_safety_report()}}
            print(json.dumps(out, indent=2))
            return 0
        if action == "purge":
            from .wake_guard import WakeClipStore

            clip_cfg = config.section("hotword")
            clips = WakeClipStore(
                clip_cfg.get("clip_dir") or None,
                enabled=bool(clip_cfg.get("save_wake_clips", False)),
                retention_h=float(clip_cfg.get("clip_retention_h", 24.0)),
                max_s=float(clip_cfg.get("clip_max_s", 5.0)))
            print(json.dumps({"purged": clips.purge()}, indent=2))
            return 0
        print(f"assist hotword {action}: daemon unavailable: {text}",
              file=sys.stderr)
        return 1


def _meeting_command(args, config) -> int:
    from pathlib import Path

    if args.meeting_action == "setup":
        from .capture import list_pw_nodes
        from .meeting import meeting_setup_text
        nodes = list_pw_nodes()
        print(meeting_setup_text(nodes, config.section("meeting").get("system_target")))
        return 0
    if args.meeting_action == "transcribe":
        from .gemini_client import GeminiClient
        from .meeting import MEETING_TRANSCRIPTION_TIMEOUT_S, MeetingService
        from .modes import ModeManager
        store = _local_store(config)
        manager = ModeManager(config, store)
        manager.refresh()  # one-shot CLI: no resident monitor to snapshot from
        service = MeetingService(
            config, store, GeminiClient(config, store), mode_manager=manager)
        result = asyncio.run(service.transcribe_dual_async(
            Path(args.mic_wav), Path(args.system_wav), title=args.title,
            pyannote_refine=args.pyannote,
            deadline=time.monotonic() + MEETING_TRANSCRIPTION_TIMEOUT_S))
        store.close()
        print(result.transcript)
        print(f"\nNote: {result.note_path} · diarization: {result.backend}", file=sys.stderr)
        return 0
    # start / stop need the daemon (it owns the session)
    method = f"meeting.{args.meeting_action}"
    params = {"title": args.title} if args.meeting_action == "stop" else {}
    try:
        out = call(config.socket_path, method, params, timeout=900.0)
    except DaemonUnavailable as exc:
        print(f"daemon unavailable (meeting capture lives there): {exc}", file=sys.stderr)
        return 1
    if args.meeting_action == "start":
        print("Meeting capture ON (mic + system, separate channels). "
              "Stop: assist meeting stop")
    else:
        print(out.get("transcript_preview", ""))
        print(f"\nNote: {out.get('note_path')} · turns: {out.get('turns')} · "
              f"{out.get('backend')}")

    return 0


def _event_command(args, config) -> int:
    """`assist event …` — the field tool (Blueprint v2).

    start/stop/status/speaker go through the daemon (it owns capture). Stop
    and status degrade to disk assembly with the daemon gone (§5 recovery).
    """
    from pathlib import Path

    action = args.event_action

    if action == "spike":
        from .event_spike import run_both, run_spike, write_decision

        wav_path = Path(args.wav) if args.wav else None
        out = Path(args.out) if args.out else (
            config.data_dir / "events" / "event-spike.json")

        if wav_path is not None:
            # Real-measurement run: push the owner's WAV through BOTH routes
            # and label every number with the route it came from. The batch
            # route is the one event segments actually use on row 3 — it was
            # never measured before (hardware bug: twice "confirmed row 3"
            # without actually running the batch call, and --wav was being
            # silently ignored because no batch route existed).
            result = run_both(config, wav_path=wav_path, minutes=args.minutes)
            write_decision(result, out)

            print(f"§0 spike · mode={result['mode']} · wav={wav_path}")
            print()
            for label in ("transcribe-live", "batch"):
                route_res = result["routes"].get(label)
                if route_res is None:
                    continue
                tag = "[LIVE ]" if label == "transcribe-live" else "[BATCH]"
                print(f"  {tag} route={route_res.get('route')} · "
                      f"model={route_res.get('model')} · "
                      f"{route_res.get('minutes', 0):.2f} min · "
                      f"{route_res.get('wav_size_mb', 0)} MB")
                print(f"         accepted: {route_res.get('accepted')} · "
                      f"full transcript: {route_res.get('full_transcript')} · "
                      f"tokens: {route_res.get('tokens')}"
                      f"{'' if route_res.get('tokens_measured') else ' (ESTIMATED — not measured)'}"
                      f" · latency: {route_res.get('latency_s')}s")
                if route_res.get("error"):
                    err = route_res["error"]
                    print(f"         ERROR: {err}")
                if route_res.get("size_rejection"):
                    math = route_res.get("call_math") or {}
                    print("         → batch route rejected WAV for size/duration.")
                    print(f"         suggested default: "
                          f"{route_res.get('suggested_segment_minutes')} min segments")
                    print(f"         10 h call math: {math.get('summary', '')}")
                elif label == "batch" and route_res.get("call_math"):
                    math = route_res["call_math"]
                    print(f"         10 h call math: {math.get('summary', '')}")
                print()
            decision = result["decision"]
            print(f"  Decision: row {decision['row']} → {decision['route']} · "
                  f"{decision['segment_minutes']} min segments · "
                  f"switch flush: {decision['switch_flush']}")
            print(f"  {decision['reason']}")
            print(f"  saved: {out}")
            return 0

        # Synthesized fallback (no --wav): only the live route is exercised.
        # The report is labelled [LIVE] so nobody mistakes it for a batch-
        # route measurement — real batch numbers require a real WAV.
        result = run_spike(config, minutes=args.minutes)
        write_decision(result, out)
        decision = result["decision"]
        print(f"§0 spike · mode={result['mode']} · model={result['model']} "
              f"(synthesized {result['minutes']:.1f} min — LIVE route only; "
              f"pass --wav <real-segment.wav> to measure the batch route)")
        print(f"  [LIVE] full transcript: {result['full_transcript']} · "
              f"tokens: {result['tokens']}"
              f"{'' if result['tokens_measured'] else ' (ESTIMATED — not measured)'}"
              f" · latency: {result['latency_s']}s")
        print(f"  Decision: row {decision['row']} → {decision['route']} · "
              f"{decision['segment_minutes']} min segments · "
              f"switch flush: {decision['switch_flush']}")
        print(f"  {decision['reason']}")
        print(f"  saved: {out}")
        return 0

    if action == "start":
        params = {"title": args.title, "speakers": args.speakers,
                  "segment_minutes": args.segment_minutes,
                  "source": args.source, "battery_ok": bool(args.battery_ok),
                  "no_transcribe": bool(args.no_transcribe)}
        try:
            out = call(config.socket_path, "event.start", params, timeout=60.0)
        except DaemonUnavailable as exc:
            print(f"daemon unavailable (event capture lives there): {exc}",
                  file=sys.stderr)
            return 1
        if out.get("state") == "needs-battery-ok":
            detail = (out.get("preflight") or {}).get("power", {}).get("detail", "")
            print(f"on battery ({detail}) — plug in for a 10 h event, or confirm.",
                  file=sys.stderr)
            if not sys.stdin.isatty():
                print("non-interactive: re-run with --battery-ok to confirm.",
                      file=sys.stderr)
                return 1
            if input("Run on battery anyway? [y/N] ").strip().lower() not in ("y", "yes"):
                print("not started.", file=sys.stderr)
                return 1
            params["battery_ok"] = True
            out = call(config.socket_path, "event.start", params, timeout=60.0)
        if out.get("state") == "refused":
            for refusal in (out.get("preflight") or {}).get("refusals", []):
                print(f"refused: {refusal}", file=sys.stderr)
            return 1
        if out.get("state") == "already-event":
            print(f"Already running: {out.get('title')} · Document: "
                  f"{out.get('document')}")
            return 0
        print("Event capture ON (segments → live document). Stop: assist event stop")
        if args.no_transcribe:
            print("transport: fake — no calls will be made")
        else:
            print(f"transport: {out.get('transport', 'real transcription')}")
        print(f"Document: {out.get('document')}")
        if out.get("txt_document"):
            print(f"Live text: {out.get('txt_document')}")
        print("Open the .txt in your editor; edit freely above the tail; "
              "new text arrives at the bottom.")
        for warning in (out.get("preflight") or {}).get("warnings", []):
            print(f"  WARN {warning}", file=sys.stderr)
        return 0

    if action == "stop":
        try:
            out = call(config.socket_path, "event.stop", {}, timeout=15.0)
        except DaemonUnavailable:
            # §5 recovery: the state file + segments are enough — assemble.
            from .event import recover_event

            out = recover_event(config)
        if out.get("state") == "not-running":
            print("no event running.")
            return 0
        print(f"Document: {out.get('document')}")
        print(f"words: {out.get('word_count')} · segments: {out.get('segments')} · "
              f"done: {out.get('transcribed')} · queued/deferred: "
              f"{out.get('queued', len(out.get('deferred') or []))}")
        for row in out.get("deferred") or []:
            print(f"  deferred seg {row.get('index', 0):03d} — audio kept: "
                  f"{row.get('wav')}")
        return 0

    if action == "status":
        try:
            out = call(config.socket_path, "event.status", {}, timeout=10.0)
        except DaemonUnavailable:
            from .event import status_from_disk

            out = status_from_disk(config)
        print(json.dumps(out, separators=(",", ":")))
        return 0

    if action == "edit":
        try:
            out = call(config.socket_path, "event.edit", {
                "segment": args.segment, "base_text": args.base_text,
                "text": args.text}, timeout=15.0)
        except DaemonUnavailable as exc:
            print(f"daemon unavailable (event document edit): {exc}", file=sys.stderr)
            return 1
        print(json.dumps(out, separators=(",", ":")))
        return 0 if out.get("state") in ("edited", "conflict-appended") else 1

    if action == "rename":
        try:
            out = call(config.socket_path, "event.rename", {
                "selector": args.selector, "new_name": args.new_name}, timeout=15.0)
        except DaemonUnavailable:
            from .event import (
                events_root,
                export_event_document,
                latest_event_dir,
                rename_event_speaker,
            )
            event_dir = latest_event_dir(events_root(config))
            if event_dir is None:
                print("no event found.", file=sys.stderr)
                return 1
            out = rename_event_speaker(event_dir, args.selector, args.new_name)
            out["export"] = str(export_event_document(event_dir, "md"))
        if out.get("state") == "not-running":
            print("no event found.", file=sys.stderr)
            return 1
        print(f"Renamed {out.get('old_name')} to {out.get('new_name')} in labels; "
              f"copy: {out.get('export')}")
        return 0

    if action == "export":
        try:
            out = call(config.socket_path, "event.export", {"format": args.format},
                       timeout=15.0)
        except DaemonUnavailable:
            from .event import events_root, export_event_document, latest_event_dir
            event_dir = latest_event_dir(events_root(config))
            if event_dir is None:
                print("no event found.", file=sys.stderr)
                return 1
            out = {"state": "exported", "format": args.format,
                   "path": str(export_event_document(event_dir, args.format))}
        if out.get("state") != "exported":
            print("no event found.", file=sys.stderr)
            return 1
        print(out.get("path"))
        return 0

    if action == "speaker":
        if args.name == "next":
            params = {"next": True}
        elif args.name:
            params = {"name": args.name}
        else:
            params = {}
        try:
            out = call(config.socket_path, "event.speaker", params, timeout=5.0)
        except DaemonUnavailable as exc:
            print(f"daemon unavailable (speaker state lives there): {exc}",
                  file=sys.stderr)
            return 1
        if out.get("state") == "not-running":
            print("no event running.")
            return 0
        if not params:
            print(f"Speaker: {out.get('active_speaker')} · "
                  f"elapsed {out.get('elapsed_s', 0):.0f}s · "
                  f"roster: {', '.join(out.get('roster') or [])}")
        else:
            print(f"Speaker: {out.get('active_speaker')}")
        return 0
    return 2


def _class_command(args, config) -> int:
    """`assist class [on|off|toggle|status]` — one toggle, visible everywhere."""
    from .presence import PresenceService

    action = getattr(args, "action", "status") or "status"
    try:
        if action == "status":
            out = call(config.socket_path, "class.status", timeout=5.0)
        elif action == "toggle":
            out = call(config.socket_path, "class.toggle", timeout=5.0)
        else:
            out = call(config.socket_path, "class.set",
                       {"enabled": action == "on"}, timeout=5.0)
    except DaemonUnavailable:
        store = _local_store(config)
        presence = PresenceService(config, store)
        if action == "toggle":
            status = presence.toggle()
        elif action in ("on", "off"):
            status = presence.set_enabled(action == "on")
        else:
            status = presence.status()
        out = {"class_mode": status.as_dict(),
               "note": "stored locally; the daemon will observe it"}
        store.close()
    mode = out["class_mode"]
    if action == "status":
        print(json.dumps(out, indent=2))
    else:
        print("Class mode: " + ("ON — voice out OFF, spoken acks OFF, knocks "
                                "silent, initiative urgent-only; console fully usable"
                                if mode["enabled"] else "OFF — normal voice and initiative"))
    return 0


def _initiative(config, store=None):
    from .initiative import InitiativeService
    from .presence import PresenceService
    from .store import Store

    owned = store is None
    store = store or Store(config.db_path)
    presence = PresenceService(config, store)
    service = InitiativeService(config, store, presence=presence)
    return service, store, owned


def _knock_command(args, config) -> int:
    """`assist knock …` — the only signal that means "she wants to talk"."""
    action = getattr(args, "knock_action", None) or "list"
    if action in ("list", "status") and not getattr(args, "local", False):
        try:
            out = call(config.socket_path,
                       "knock.list" if action == "list" else "initiative.status",
                       {"status": None if getattr(args, "all", False) else "pending"},
                       timeout=5.0)
            if getattr(args, "json", False):
                print(json.dumps(out, indent=2))
                return 0
            if action == "status":
                print(json.dumps(out, indent=2))
                return 0
            knocks = out.get("knocks") or []
            if not knocks:
                print("no knocks — she has nothing with a citable reason")
            for knock in knocks:
                print(f"#{knock['id']} [{knock['kind']}/{knock['urgency']}] "
                      f"{knock['topic']}\n    reason: {knock['reason']}")
            return 0
        except DaemonUnavailable:
            pass  # the store is local and authoritative; fall through

    # BH-K32: mutating actions go to the daemon FIRST — it owns the
    # WakeGuard (wake-knock authentication + pending-audio zeroing),
    # the conversation the accepted reason opens, and signal delivery.
    # The old local-only path fabricated "voice · first line" success,
    # wedged the guard in wake_knock, and delivered no signal at all.
    # The local store is the fallback for a stopped daemon only.
    out = None
    if action in ("raise", "accept", "decline", "later", "ignore", "due") \
            and not getattr(args, "local", False):
        if action == "raise":
            params = {"topic": args.topic, "reason": args.reason,
                      "kind": args.kind, "urgency": args.urgency,
                      "referent": args.referent,
                      "commitment_id": args.commitment}
        elif action == "later":
            params = {"id": args.id, "hours": args.hours}
        elif action == "due":
            params = {}
        else:  # accept / decline / ignore
            params = {"id": args.id}
        try:
            out = call(config.socket_path, f"knock.{action}", params,
                       timeout=30.0 if action in ("accept", "raise", "due")
                       else 10.0)
        except DaemonOutcomeUnknown as exc:
            print(f"assist knock {action}: outcome unknown; not retried locally: {exc}",
                  file=sys.stderr)
            return 1
        except DaemonUnavailable:
            out = None  # local fallback below
        except Exception as exc:  # a daemon refusal is an answer (BH-K12)
            print(_refusal_text(exc), file=sys.stderr)
            return 2

    if out is None:
        service, store, owned = _initiative(config)
        try:
            if action == "list":
                status = None if getattr(args, "all", False) else "pending"
                knocks = [service.get(k["id"]) if status == "pending" else k
                          for k in store.list_knocks(status, limit=100)]
                out = {"knocks": knocks, "status": service.status()}
            elif action == "status":
                out = {"initiative": service.status(),
                       "class_mode": service.presence.status().as_dict()
                       if service.presence else {}}
            elif action == "due":
                out = {"raised": service.check_due()}
            elif action == "raise":
                out = {"knock": service.raise_knock(
                    topic=args.topic, reason=args.reason, kind=args.kind,
                    urgency=args.urgency, referent=args.referent,
                    commitment_id=args.commitment)}
            elif action == "accept":
                knock = service.get(args.id)
                if knock.get("kind") == "wake":
                    raise ValueError(
                        f"refused: wake-knock #{args.id} can only be accepted "
                        "by the running daemon's wake guard — its pending "
                        "audio is RAM-only and died with the daemon. Start "
                        "the daemon, or decline the knock instead.")
                out = service.accept(args.id)
            elif action == "decline":
                out = service.decline(args.id)
            elif action == "later":
                out = service.later(args.id, hours=args.hours)
            elif action == "ignore":
                out = service.ignore(args.id)
            else:
                raise ValueError(f"unknown knock action {action!r}")
        except Exception as exc:
            print(_refusal_text(exc), file=sys.stderr)
            return 2
        finally:
            if owned:
                store.close()

    if getattr(args, "json", False):
        print(json.dumps(out, indent=2))
        return 0
    if action == "raise":
        print(f"knock #{out['knock']['id']} — {out['knock']['reason']}")
    elif action == "accept":
        print(f"{out['open']} · first line: {out['first_line']}")
    elif action == "decline":
        print(f"declined — no follow-up on {out['knock']['topic']!r}")
    elif action == "later":
        print(f"snoozed until {out['snoozed_until']} and written to "
              f"commitment memory (#{out['commitment']['commitment_id']})")
    elif action == "ignore":
        print(f"ignored {out['ignore_count']}×"
              + (" — topic retired" if out["retired"] else
                 f" (retires at {out['threshold']})"))
    elif action == "due":
        print(f"{len(out['raised'])} due follow-up(s) raised")
    else:
        print(json.dumps(out, indent=2))
    return 0


def _forget_message(topic: str, forgotten: int) -> str:
    """Say what was actually searched, not a stale no-argument promise (BH-J5)."""
    if forgotten:
        return f"Forgotten: {forgotten} fact(s) matching {topic!r}."
    return f"Forgotten: 0 fact(s) matching {topic!r}. No active fact matched."


def _refusal_text(exc: Exception) -> str:
    """One `refused:` prefix, whichever layer wrote the sentence (BH-J6)."""
    text = str(exc)
    return text if text.lower().startswith("refused") else f"refused: {text}"


def _privacy_command(args, config) -> int:
    """`assist privacy …` — awareness, not a mode.

    `status` shows whether company is present; `company`/`alone` say it directly;
    `toggle` flips it. The same words spoken to her work too ("I'm not alone").
    """
    action = getattr(args, "privacy_action", None) or "status"
    wanted = {"company": True, "alone": False}.get(action)
    try:
        if action in ("company", "alone", "toggle"):
            method = "privacy.toggle" if action == "toggle" else "privacy.set"
            params = {} if action == "toggle" else {"company": wanted}
            out = call(config.socket_path, method, params, timeout=5.0)
        else:
            out = call(config.socket_path, "privacy.status", timeout=5.0)
    except DaemonUnavailable:
        from .disclosure import DisclosureService

        store = _local_store(config)
        disclosure = DisclosureService(config, store)
        if action in ("company", "alone", "toggle"):
            status = (disclosure.toggle(source="owner command")
                      if action == "toggle" else
                      disclosure.set_company(wanted, source="owner command"))
        else:
            status = disclosure.status()
        out = {"company": status,
               "note": "stored locally; the daemon will observe it"}
        store.close()
    print(json.dumps(out, indent=2))
    return 0


def _showoff_command(args, config) -> int:
    """`assist showoff …` — owner surfaces only. Entry is voice-only by design."""
    action = getattr(args, "showoff_action", None) or "status"
    try:
        if action == "status":
            out = call(config.socket_path, "showoff.status", timeout=5.0)
        elif action == "exit":
            out = call(config.socket_path, "showoff.exit",
                       {"reason": "owner_hotkey"}, timeout=10.0)
        else:
            out = call(config.socket_path, "showoff.demo",
                       {"action": getattr(args, "demo_action", "list"),
                        "name": getattr(args, "name", None),
                        "content": getattr(args, "content", "")}, timeout=30.0)
    except DaemonUnavailable as exc:
        if action == "status":
            out = {"showoff": {"active": False, "permissions": [],
                               "note": f"daemon unavailable: {exc}"}}
        else:
            print(f"showoff {action}: {exc}", file=sys.stderr)
            return 1
    print(json.dumps(out, indent=2))
    return 0


def _commitment_command(args, config) -> int:
    """Commitment memory: only the user (or an accepted proposal) creates one."""
    service, store, owned = _initiative(config)
    try:
        if args.commitment_action == "add":
            out = service.create_commitment(args.text, origin=args.origin)
        else:
            out = {"commitments": store.list_facts(kind="commitment")}
    except Exception as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    finally:
        if owned:
            store.close()
    print(json.dumps(out, indent=2))
    return 0


def _print_snapshot(snapshot: dict, *, messages: int = 12) -> None:
    """Human rendering of the same snapshot the QML panel binds to."""
    conversation = snapshot.get("conversation") or {}
    counts = snapshot.get("counts") or {}
    mode = snapshot.get("class_mode") or {}
    print("── Tiema · console ─────────────────────────────────────────")
    company = snapshot.get("company") or {}
    if company.get("company"):
        print("company present — secrets and private plans withheld; "
              "behaviour and ordinary memory still allowed")
    print(f"class mode: {'ON' if mode.get('enabled') else 'off'}"
          + (f" · suggestion: {mode['suggestion']}" if mode.get("suggestion") else "")
          + f" · conversation #{conversation.get('id')}"
          + f" · holding {counts.get('holding', 0)} · parked {counts.get('parked', 0)}")
    if snapshot.get("daemon", {}).get("running") is False:
        print(f"daemon down: {snapshot['daemon'].get('reason')}")
    for message in (conversation.get("messages") or [])[-messages:]:
        who = "you" if message["role"] == "user" else "tiema"
        channel = f"[{message.get('channel', 'voice')}]"
        print(f"{who} {channel}: {message['text']}")
    knocks = snapshot.get("knocks") or []
    if knocks:
        print("\nwants to talk (a knock always carries its reason):")
        for knock in knocks:
            print(f"  #{knock['id']} [{knock['urgency']}] {knock['topic']}: {knock['reason']}")
    plans = snapshot.get("pending_plans") or []
    if plans:
        print("\npending plans:")
        for plan in plans:
            print(f"  #{plan['id']} {plan['root']} · {plan['status']} "
                  f"({plan['placed']}/{plan['total']})")
    jobs = snapshot.get("job_progress") or []
    if jobs:
        print("\njob progress:")
        for job in jobs:
            print(f"  {job['label']} · {job['status']}")
    parked = snapshot.get("parked_items") or []
    if parked:
        print(f"\nparked for review: {len(parked)} item(s) — `assist review list`")
    queue = snapshot.get("offline_queue") or {}
    if queue.get("counts"):
        print("offline queue: " + ", ".join(f"{k}={v}" for k, v in sorted(queue["counts"].items())))
    holding = snapshot.get("holding") or []
    if holding:
        print("\nholding for you:")
        for item in holding:
            print(f"  #{item['id']} [{item['kind']}] {item['title']}"
                  + (f" — {item['detail']}" if item.get("detail") else ""))
    showoff = snapshot.get("showoff") or {}
    if showoff.get("active"):
        print(f"\nSHOW-OFF MODE ON — {showoff.get('announcement', '')}")
    print("─────────────────────────────────────────────────────────────")


def _talk_command(args, config) -> int:
    """`assist talk` — CLI parity with the console panel.

    One conversation: `console.say` goes through the same `_ask` handler the
    voice path uses, so a session started by voice continues here with full
    context. The panel and this command render the same daemon snapshot.
    """
    text = (getattr(args, "text", None) or "").strip()
    try:
        if text:
            result = call(config.socket_path, "console.say",
                          {"text": text}, timeout=120.0)
            print(result["reply"])
            return 0
        snapshot = call(config.socket_path, "console.state", timeout=5.0)
    except DaemonUnavailable as exc:
        print(f"assist talk: the console lives in the daemon ({exc}). "
              "Start it with: systemctl --user start assistant", file=sys.stderr)
        return 1
    except (RuntimeError, OSError) as exc:
        print(f"assist talk: {exc}", file=sys.stderr)
        return 1
    _print_snapshot(snapshot)
    print("Continue here, or /state /class on|off /company on|off /knock "
          "/accept N /decline N /later N /showoff /quit")
    while True:
        try:
            line = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue
        if line in ("/quit", "/exit"):
            return 0
        if line == "/help":
            print("/state · /class on|off|toggle · /company on|off · /knock · "
                  "/accept N · /decline N · /later N · /showoff status|exit · /quit")
            continue
        if line == "/state":
            try:
                _print_snapshot(call(config.socket_path, "console.state", timeout=5.0))
            except (DaemonUnavailable, DaemonError) as exc:
                print(f"state unavailable: {exc}", file=sys.stderr)
            continue
        if line.startswith("/class"):
            parts = line.split()
            action = parts[1] if len(parts) > 1 else "status"
            try:
                if action == "status":
                    out = call(config.socket_path, "class.status", timeout=5.0)
                    print(json.dumps(out["class_mode"], indent=2))
                elif action == "toggle":
                    out = call(config.socket_path, "class.toggle", timeout=5.0)
                    print("class mode " + ("ON" if out["class_mode"]["enabled"] else "OFF"))
                else:
                    out = call(config.socket_path, "class.set",
                               {"enabled": action == "on"}, timeout=5.0)
                    print("class mode " + ("ON" if out["class_mode"]["enabled"] else "OFF"))
            except (DaemonUnavailable, DaemonError) as exc:
                print(f"class command failed: {exc}", file=sys.stderr)
            continue
        if line.startswith("/company"):
            parts = line.split()
            action = parts[1] if len(parts) > 1 else "status"
            try:
                if action in ("on", "off"):
                    out = call(config.socket_path, "privacy.set",
                               {"company": action == "on"}, timeout=5.0)
                else:
                    out = call(config.socket_path, "privacy.status", timeout=5.0)
                print(json.dumps(out["company"], indent=2))
            except (DaemonUnavailable, DaemonError) as exc:
                print(f"privacy command failed: {exc}", file=sys.stderr)
            continue
        if line.startswith("/knock"):
            try:
                out = call(config.socket_path, "knock.list", timeout=5.0)
                for knock in out["knocks"]:
                    print(f"#{knock['id']} [{knock['urgency']}] {knock['topic']}: "
                          f"{knock['reason']}")
                if not out["knocks"]:
                    print("no knocks — she has no reason to interrupt")
            except (DaemonUnavailable, DaemonError) as exc:
                print(f"knock list unavailable: {exc}", file=sys.stderr)
            continue
        if line.split()[0] in ("/accept", "/decline", "/later"):
            parts = line.split()
            if len(parts) != 2 or not parts[1].lstrip("#").isdigit():
                print("usage: /accept N | /decline N | /later N")
                continue
            method = {"accept": "knock.accept", "decline": "knock.decline",
                      "later": "knock.later"}[parts[0][1:]]
            try:
                out = call(config.socket_path, method, {"id": int(parts[1].lstrip("#"))},
                           timeout=30.0)
                print(json.dumps(out, indent=2))
            except (DaemonUnavailable, DaemonError) as exc:
                print(f"{parts[0]} failed: {exc}", file=sys.stderr)
            continue
        if line.startswith("/showoff"):
            parts = line.split()
            action = parts[1] if len(parts) > 1 else "status"
            try:
                if action in ("exit", "stop", "off"):
                    out = call(config.socket_path, "showoff.exit",
                               {"reason": "owner_stop"}, timeout=10.0)
                else:
                    out = call(config.socket_path, "showoff.status", timeout=5.0)
                print(json.dumps(out, indent=2))
            except (DaemonUnavailable, DaemonError) as exc:
                print(f"show-off: {exc}", file=sys.stderr)
            continue
        try:
            result = call(config.socket_path, "console.say", {"text": line},
                          timeout=120.0)
            print(f"tiema [console]: {result['reply']}")
            speech = result.get("speech") or {}
            if speech.get("muted"):
                print(f"  (voice silent: {speech.get('reason', 'class mode')})")
        except (DaemonUnavailable, DaemonError) as exc:
            print(f"assist talk: {exc}", file=sys.stderr)


def _console_command(args, config) -> int:
    if getattr(args, "follow", False):
        from .console import stream_console

        try:
            for snapshot in stream_console(config.socket_path):
                print(json.dumps(snapshot), flush=True)
        except KeyboardInterrupt:
            pass
        return 0
    try:
        snapshot = call(config.socket_path, "console.state", timeout=5.0)
    except DaemonUnavailable:
        from .console import ConsoleService
        from .presence import PresenceService

        store = _local_store(config)
        snapshot = ConsoleService(config, store,
                                  presence=PresenceService(config, store)).snapshot()
        store.close()
        snapshot.setdefault("daemon", {"running": False,
                                       "reason": "daemon down — local snapshot"})
    if getattr(args, "json", False):
        print(json.dumps(snapshot, indent=2))
    else:
        _print_snapshot(snapshot)
    return 0


def _mode_command(args, config) -> int:
    value = getattr(args, "mode_value", None)
    try:
        if value:
            out = call(config.socket_path, "mode.set", {"mode": value}, timeout=10.0)
        else:
            out = call(config.socket_path, "mode.status", timeout=5.0)
    except DaemonUnavailable:
        from .modes import ModeManager

        store = _local_store(config)
        manager = ModeManager(config, store)
        status = (manager.request_preference(value) if value else manager.status())
        out = {"connectivity": status.as_dict(), "cloud_queue": store.cloud_job_counts(),
               "note": "stored locally; daemon will observe it"}
        store.close()
    print(json.dumps(out, indent=2))
    return 0


def _running_code_check(config) -> dict:
    """Is the running daemon older than the code on disk? Then fixes aren't live."""
    name = "running code"
    try:
        status = call(config.socket_path, "status", timeout=3.0)
        started = time.time() - float(status["uptime_s"])
    except Exception:
        return _check(name, True, "daemon not running — nothing to compare", warn_only=True)
    newest = max(p.stat().st_mtime for p in Path(__file__).parent.glob("*.py"))
    if newest <= started:
        return _check(name, True, "the running daemon started after the last code change")
    return _check(name, False,
                  "the running daemon started before the last code change, so it is still "
                  "the old Tiema — systemctl --user restart assistant", warn_only=True)


def _voice_command(args, config) -> int:
    from .tts import SpeechService

    action = args.voice_action
    if action == "cleanup":
        # Deliberately NOT a daemon call: reaping leftovers matters exactly when
        # the daemon is the thing that died (VB-10).
        from .proc import audio_child_names, reap_orphans

        names = audio_child_names(config)
        report = reap_orphans(names=names)
        print(json.dumps(report, indent=2))
        if report["killed"]:
            print(f"released {len(report['killed'])} orphaned audio process(es): "
                  + ", ".join(report["detail"])
                  + " — the PipeWire sink/microphone is free again")
        elif report["failed"]:
            print("could not signal: " + ", ".join(
                f"{f['name']}({f['pid']}): {f['error']}" for f in report["failed"]))
        else:
            print("no orphaned audio children: nothing is holding the sink or the mic "
                  f"(checked {'/'.join(names)})")
        return 0 if not report["remaining"] and not report["failed"] else 1
    if action == "status":
        method, params = "speech.status", {}
    elif action == "models":
        method, params = "speech.models", {}
    elif action == "warm":
        method, params = "speech.warm", {}
    elif action == "audition":
        method, params = "speech.audition", ({"text": args.text} if args.text else {})
    elif action == "select":
        method, params = "speech.select", {"candidate": args.candidate}
    else:
        method, params = "speech.say", {"text": args.text, "play": not args.no_play}
    try:
        out = call(config.socket_path, method, params,
                   timeout=600.0 if action in ("audition", "warm", "say") else 30.0)
    except DaemonUnavailable:
        store = _local_store(config)
        speech = SpeechService(config, store)
        try:
            if action == "status":
                out = {"voice": speech.status()}
            elif action == "models":
                from .gemini_client import GeminiClient

                out = GeminiClient(config, store).list_models()
            elif action == "warm":
                out = {"warmed": speech.warm_ack_cache(), "voice": speech.status()}
            elif action == "audition":
                out = {"audition": speech.generate_auditions(args.text)}
            elif action == "select":
                selected = speech.select_voice(args.candidate)
                out = {"selected": selected.as_dict(), "voice": speech.status()}
            else:
                out = {"speech": speech.speak(args.text, play=not args.no_play).as_dict()}
        except ValueError as exc:
            # A refused candidate/text is an ANSWER, not a crash (BUG 7 class:
            # every entry point must return, never raise into a traceback).
            print(_refusal_text(exc), file=sys.stderr)
            return 2
        finally:
            store.close()
    print(json.dumps(out, indent=2))
    if action == "audition":
        for candidate in out.get("audition", {}).get("candidates", []):
            print(f"{candidate['voice_id']}: {candidate['status']} · "
                  f"{candidate.get('audio_path') or candidate.get('error', '')}")
    return 0


def _queue_command(args, config) -> int:
    action = args.queue_action
    try:
        if action == "list":
            out = call(config.socket_path, "queue.list",
                       {"status": args.status, "limit": args.limit},
                       timeout=15.0)
        elif action == "drain":
            out = call(config.socket_path, "queue.drain", timeout=900.0)
        elif action == "approve":
            out = call(config.socket_path, "queue.approve",
                       {"job_id": args.job_id}, timeout=15.0)
        else:
            out = call(config.socket_path, "queue.enqueue_external",
                       {"action": args.action_name, "description": args.description},
                       timeout=15.0)
    except DaemonOutcomeUnknown as exc:
        print(f"queue: daemon may have applied the request; not retried locally: {exc}",
              file=sys.stderr)
        return 1
    except DaemonUnavailable:
        from .gemini_client import GeminiClient
        from .modes import ModeManager
        from .offline_queue import CloudQueue

        store = _local_store(config)
        queue = CloudQueue(config, store, GeminiClient(config, store),
                           ModeManager(config, store))
        try:
            if action == "list":
                out = {"jobs": queue.list_jobs(args.status, args.limit),
                       "counts": store.cloud_job_counts()}
            elif action == "drain":
                out = queue.drain()
            elif action == "approve":
                out = {"job": queue.approve(args.job_id)}
            else:
                out = {"job_id": queue.enqueue_external(args.action_name, args.description),
                       "status": "awaiting_approval"}
        except ValueError as exc:
            # A refused job id is an ANSWER, not a traceback (BUG 7 class).
            print(_refusal_text(exc), file=sys.stderr)
            return 2
        finally:
            store.close()
    if action == "list":
        for job in out.get("jobs", []):
            print(f"#{job['id']} [{job['status']}] {job['kind']} · {job.get('payload', {})}")
        print(f"Counts: {out.get('counts') or 'empty'}")
    else:
        print(json.dumps(out, indent=2))
    return 0


def _plan_command(args, config) -> int:
    """`assist plan …` — plans via daemon (async) or locally."""
    import time as _time

    if args.plan_action == "apply":
        params = {"plan_id": args.plan_id, "include_review": args.include_review,
                  "allow_tripwire": args.allow_tripwire}
        try:
            report = call(config.socket_path, "plan.apply", params, timeout=900.0)
        except DaemonUnavailable as exc:
            if isinstance(exc, RuntimeError) and "socket" not in str(exc):
                print(f"assist: {exc}", file=sys.stderr)
                return 1
            from dataclasses import asdict

            from .executor import Executor
            store = _local_store(config)
            plan = store.get_plan(args.plan_id)
            spec = next((r for r in config.organise_roots()
                         if plan and r["path"] == plan["root"]), None)
            if spec is None:
                print("plan root not in config", file=sys.stderr)
                return 1
            try:
                report = asdict(Executor(config, store).apply_plan(
                    args.plan_id, spec, include_review=args.include_review,
                    allow_tripwire=args.allow_tripwire))
            except PermissionError as perm:
                print(f"assist: {perm}", file=sys.stderr)
                return 1
            store.close()
        print(f"Applied plan #{args.plan_id}: {report['applied']} filed, "
              f"{report['conflicts']} conflict(s) to _Conflicts, "
              f"{report['skipped']} skipped, {len(report['refused'])} refused"
              + (" [HALTED]" if report["halted"] else "")
              + (" [CAPPED]" if report["capped"] else ""))
        for refusal in report["refused"]:
            print(f"  refused: {refusal}")
        print(f"Undo any time: assist undo --plan {args.plan_id}")
        return 0

    if args.plan_action == "list":
        try:
            plans = call(config.socket_path, "plan.list", timeout=10.0)["plans"]
        except DaemonUnavailable:
            from .store import Store
            store = Store(config.db_path)
            plans = store.list_plans()
            store.close()
        for plan in plans:
            print(f"#{plan['id']} [{plan['status']}/{plan['mode']}] {plan['root']} — "
                  f"tier0 placed {plan['placed_tier0']}/{plan['total']}, "
                  f"abstained {plan['abstained']} · {plan.get('shadow_log_path') or ''}")
        return 0

    if args.plan_action == "show":
        try:
            data = call(config.socket_path, "plan.show",
                        {"plan_id": args.plan_id, "decision": args.decision}, timeout=30.0)
        except DaemonUnavailable:
            from .store import Store
            store = Store(config.db_path)
            plan = store.get_plan(args.plan_id)
            data = {"plan": plan, "items": store.plan_items(args.plan_id, args.decision)}
            store.close()
        plan = data["plan"]
        if plan is None:
            print(f"no plan {args.plan_id}", file=sys.stderr)
            return 1
        print(f"Plan #{plan['id']} [{plan['status']}] root={plan['root']} mode={plan['mode']}")
        print(f"Shadow log: {plan.get('shadow_log_path')}")
        for item in data["items"]:
            print(f"  [{item['decision']:8}] {item['src']} -> {item['dest'] or '—'} "
                  f"({item['confidence']}, {item['rule']}): {item['reason']}")
        return 0

    # build: daemon runs async (§18) — poll plan.show until ready.
    try:
        build_params = {"root": args.root, "tiers": args.tiers}
        started = call(config.socket_path, "plan.build", build_params,
                       timeout=10.0)["started"]
    except DaemonUnavailable:
        from .gemini_client import GeminiClient
        from .modes import ModeManager
        from .offline_queue import CloudQueue
        from .organiser import OrganiserService
        from .store import Store
        store = Store(config.db_path)
        client = GeminiClient(config, store)
        manager = ModeManager(config, store)
        offline = manager.status().is_offline
        service = OrganiserService(config, store, client)
        queue = CloudQueue(config, store, client, manager)
        for spec in config.organise_roots():
            if args.root and spec["path"] != args.root:
                continue
            result = service.build_plan(spec, with_llm_tiers=args.tiers and not offline)
            _print_plan_summary(result)
            if args.tiers and offline:
                job_id = queue.enqueue_plan_tiers(spec["path"], result["plan_id"])
                print(f"Offline: Tier 1/2 judgement queued as job #{job_id}.")
        store.close()
        return 0
    for entry in started:
        plan_id = entry["plan_id"]
        print(f"Building shadow plan #{plan_id} for {entry['root']}…", file=sys.stderr)
        if entry.get("tiers") == "queued-offline":
            print("Offline: Tier 0 now; Tier 1/2 judgement will be queued.", file=sys.stderr)
        # BH-K8: total poll deadline. A plan row can be stuck in
        # "building" forever (the daemon restarted mid-build and its
        # build task died with it); polling it unbounded hung the CLI.
        deadline = _time.monotonic() + _PLAN_BUILD_POLL_DEADLINE_S
        while True:
            data = call(config.socket_path, "plan.show", {"plan_id": plan_id}, timeout=30.0)
            if data["plan"]["status"] != "building":
                break
            if _time.monotonic() > deadline:
                print(
                    f"plan #{plan_id} still 'building' after "
                    f"{_PLAN_BUILD_POLL_DEADLINE_S:g}s — the daemon may have "
                    f"restarted mid-build. Check `assist plan show {plan_id}`; "
                    "nothing was moved.", file=sys.stderr)
                return 1
            _time.sleep(0.5)
        plan = data["plan"]
        if plan["status"] == "failed":
            print(f"plan #{plan_id} failed: {plan.get('error')}", file=sys.stderr)
            return 1
        stats = json.loads(plan.get("stats_json") or "{}")
        _print_plan_summary({"plan_id": plan_id, "stats": stats,
                             "shadow_log": plan.get("shadow_log_path")})
    return 0


def _print_plan_summary(result: dict) -> None:
    stats = result["stats"]
    print(f"Shadow plan #{result['plan_id']}: Tier 0 placed "
          f"{stats['placed_tier0']} of {stats['loose_files']} loose files "
          f"({stats['tier0_placement_pct']}%, zero API calls); "
          f"{stats['abstained']} abstained for Tier 1/2 (Phase 4).")
    print(f"Nothing moved. Read and judge: {result['shadow_log']}")


def _local_discovery_policy(config, roots: list[str] | None):
    """Daemon-free policy: same rails whether or not assistd is running."""
    from .discovery import Policy

    kwargs = (config.discovery_policy_kwargs()
              if hasattr(config, "discovery_policy_kwargs") else {})
    policy = Policy.from_config(
        config,
        include_archives=bool(kwargs.get("include_archives", True)),
        max_entries=int(kwargs.get("max_entries", 50_000)),
        max_depth=int(kwargs.get("max_depth", 32)),
    )
    if roots:
        from dataclasses import replace

        policy = replace(policy, roots=tuple(str(r) for r in roots))
    return policy


def _protected_and_never_send(config) -> tuple[list[str], list[str]]:
    from pathlib import Path as _Path

    protected = list(config.section("policy").get("protected") or [])
    never_send = [
        str(_Path(p).expanduser())
        for p in (config.section("privacy").get("never_send_to_cloud") or [])
    ]
    return protected, never_send


def _find_command(args, config) -> int:
    """`assist find` — read-only metadata discovery (GAP-2). No content read."""
    from .discovery import locate

    policy = _local_discovery_policy(config, args.root)
    if not policy.roots:
        print("No discovery roots configured — add paths under [discovery] roots "
              "in config.toml. Nothing is searched by default, and nothing under "
              "a root is ever moved or altered.", file=sys.stderr)
        return 1
    from .store import Store

    store = Store(config.db_path) if config.discovery_policy_kwargs()["search_index"] else None
    try:
        result = locate(
            policy,
            args.terms or [],
            store=store,
            exts=args.ext,
            name_glob=args.name,
            min_size=args.min_size,
            max_size=args.max_size,
            include_archive_members=not args.no_archive_members,
            limit=args.limit,
        )
    finally:
        if store is not None:
            store.close()
    if args.json:
        print(json.dumps(result.as_dict(), indent=2))
        return 0
    for match in result.matches:
        flag = "  [never_send]" if match.never_send else ""
        kind = " (in archive)" if match.kind == "archive_member" else ""
        print(f"{match.target}{kind}  {match.size}B{flag}")
    if not result.matches:
        print("(no matches)")
    print(
        f"{result.total_matched} match(es) from {result.scanned_files} entries "
        f"across {result.scanned_roots} root(s); read-only, no content read.",
        file=sys.stderr)
    if result.skipped:
        print(f"skipped: {result.skipped}", file=sys.stderr)
    for error in result.errors[:5]:
        print(f"  problem: {error}", file=sys.stderr)
    return 0


def _inspect_command(args, config) -> int:
    from .streamread import StreamError, inspect

    protected, never_send = _protected_and_never_send(config)
    limits = config.stream_limits() if hasattr(config, "stream_limits") else {}
    try:
        result = inspect(
            args.target, protected=protected, never_send_roots=never_send,
            redact=bool(limits.get("redact_sensitive", True)))
    except StreamError as exc:
        print(f"inspect refused: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result.as_dict(), indent=2))
        return 0
    payload = result.as_dict()
    print(f"{payload['target']}")
    print(f"  format={payload['format']} size={payload['size']}B "
          f"digest={payload['digest'][:16]}… ({payload['digest_scope']})")
    if payload["never_send"]:
        print("  [never_send_to_cloud] content stays on this machine (§10.7)")
    if payload["parse_error"]:
        print(f"  PARSE ERROR: {payload['parse_error']}")
    print(json.dumps(payload["skeleton"], indent=2)[:4000])
    for note in payload["notes"]:
        print(f"  note: {note}")
    return 0


def _read_command(args, config) -> int:
    from .streamread import StreamError, read_window

    protected, never_send = _protected_and_never_send(config)
    limits = config.stream_limits() if hasattr(config, "stream_limits") else {}
    budget = min(
        int(args.bytes or limits.get("byte_budget", 65_536)),
        int(limits.get("max_bytes_per_file", 8_388_608)),
    )
    cursor = None
    if args.cursor:
        try:
            cursor = json.loads(args.cursor)
        except json.JSONDecodeError as exc:
            print(f"read refused: --cursor is not JSON ({exc})", file=sys.stderr)
            return 2
    spent = 0
    windows = 0
    while True:
        try:
            window = read_window(
                args.target, cursor,
                byte_budget=budget,
                record_limit=int(args.records or limits.get("record_limit", 200)),
                projection=args.project,
                redact=bool(limits.get("redact_sensitive", True)),
                protected=protected, never_send_roots=never_send)
        except StreamError as exc:
            print(f"read refused: {exc}", file=sys.stderr)
            return 2
        windows += 1
        if args.json:
            print(json.dumps(window.as_dict(), indent=2))
        else:
            if window.text:
                print(window.text)
            print(
                f"[window {windows}: bytes {window.byte_start}..{window.byte_end} "
                f"of {window.total_size} · records={window.records} · "
                f"eof={window.eof} · cursor={json.dumps(window.next_cursor)}]",
                file=sys.stderr)
            for note in window.notes:
                print(f"  note: {note}", file=sys.stderr)
        spent += window.byte_end - window.byte_start
        cursor = window.next_cursor
        if not args.all or window.eof:
            return 0
        cap = int(limits.get("max_bytes_per_file", 8_388_608))
        if spent >= cap:
            print(f"stopped at the [stream] max_bytes_per_file cap ({cap}B) — "
                  "continue with --cursor if this is intended", file=sys.stderr)
            return 0


def _stream_report_command(args, config) -> int:
    """What the index really extracted (GAP-3): truncation and errors named."""
    from .store import Store

    store = Store(config.db_path)
    try:
        report = store.extraction_report()
        truncated = store.search_document_metadata(truncated_only=True, limit=20)
        errored = store.search_document_metadata(error_only=True, limit=20)
    finally:
        store.close()
    if args.json:
        print(json.dumps({"report": report, "truncated": truncated,
                          "errors": errored}, indent=2))
        return 0
    totals = report["totals"] or {}
    print(f"{totals.get('docs') or 0} document(s); "
          f"{totals.get('truncated') or 0} truncated; "
          f"{totals.get('errors') or 0} parse error(s); "
          f"{totals.get('chars') or 0} chars extracted")
    for row in report["by_extractor"]:
        print(f"  {row['extractor']}: {row['docs']} doc(s), "
              f"{row['truncated'] or 0} truncated, {row['errors'] or 0} error(s)")
    if truncated:
        print("\ntruncated (stored text is NOT the whole file):")
        for row in truncated:
            print(f"  {row['path']}  ({row['extracted_chars']} chars of "
                  f"{row['size']}B)")
    if errored:
        print("\nparse errors:")
        for row in errored:
            print(f"  {row['path']}: {row['parse_error']}")
    return 0


def _print_reach_quote(summary: dict) -> None:
    # Quote untrusted material (including terminal control characters), never
    # let it print additional CLI lines or appear as the assistant's claims.
    print("  Local extract (untrusted, not verified):")
    if summary.get("quoted_title"):
        print(f"    Title: {json.dumps(summary['quoted_title'])}")
    print(f"    Excerpt: {json.dumps(summary['quoted_excerpt'])}")
    for source in summary["sources"]:
        print(f"    Source: {json.dumps(source)}")


def _reach_command(args, config) -> int:
    action = args.reach_cmd
    params = {} if action == "status" else {"url": args.url}
    timeout = 10.0 if action == "status" else float(
        config.section("reach").get("total_timeout_s", 20.0)) + 10.0
    result = call(config.socket_path, f"reach.{action}", params, timeout=timeout)
    if args.json:
        print(json.dumps(result, indent=2))
    elif action == "status":
        print(f"REACH: {'enabled' if result['enabled'] else 'disabled'}"
              f" · offline={result['offline']} · halted={result['halted']}")
        print(f"Interestingness: {'on (direct asks only)' if result['interestingness_enabled'] else 'off'}")
        print(f"Journal usage since {result['today_since']} (UTC):")
        for name, row in result["channels"].items():
            print(f"  {name}: {row['used_today']} used today; "
                  f"{row['used_last_hour']}/{row['cap_per_hour']} in the last hour")
            if last := row["last_terminal"]:
                print(f"    Last terminal: {last['terminal']} at {last['at']} ({last['action_id']})")
    else:
        print(f"{result['terminal']}: {json.dumps(result['message'])}")
        if result.get("action_id"):
            print(f"  Journal action: {result['action_id']}")
        if result.get("summary"):
            _print_reach_quote(result["summary"])
    return 0 if action == "status" or result["ok"] else 2


def _errand_command(args, config) -> int:
    action = args.errand_cmd
    if action == "start":
        budget: dict = {}
        if args.max_steps is not None:
            budget["max_steps"] = args.max_steps
        if args.max_seconds is not None:
            budget["max_seconds"] = args.max_seconds
        if args.max_api_calls is not None:
            budget["max_api_calls"] = args.max_api_calls
        params: dict = {"instruction": args.instruction}
        if args.roots:
            params["roots"] = args.roots
        if args.web_url:
            params["plan"] = [{"skill": "web.fetch", "args": {"url": args.web_url}}]
        if budget:
            params["budget"] = budget
        result = call(config.socket_path, "errand.start", params, timeout=10.0)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Errand #{result['errand_id']} started ({result['status']}): "
                  f"{result['instruction']}")
        return 0

    if action == "status":
        result = call(config.socket_path, "errand.status",
                      {"errand_id": args.errand_id}, timeout=10.0)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            b = result["budget"]
            print(f"Errand #{result['errand_id']} [{result['status']}]: "
                  f"{result['instruction']}")
            print(f"  steps: {b['steps_done']}/{b['max_steps']} · "
                  f"api_calls: {b['api_calls_used']}/{b['max_api_calls']} · "
                  f"tokens: {b['tokens_in']} in / {b['tokens_out']} out · "
                  f"shadow: ${b['shadow_cost_usd']:.6f}")
            for step in result["steps"]:
                print(f"  step {step['step_no']}: {step['skill']} [{step['status']}] "
                      f"model={step.get('model') or 'local'} "
                      f"calls={step['api_calls']} "
                      f"cost=${step['shadow_cost_usd']:.6f}")
                if step["skill"] == "web.fetch" and (receipt := step.get("result")):
                    print(f"    {receipt['terminal']}: {json.dumps(receipt['message'])}")
                    if receipt.get("observation"):
                        _print_reach_quote(receipt["observation"])
            for q in result["questions"]:
                print(f"  question #{q['id']} [{q['status']}]: {q['question']}")
            if result.get("report"):
                report = result["report"]
                # BUG-HW6: the ANSWER (groups + coverage) first; step/file
                # counts are accounting and stay below it.
                groups = report.get("groups") or []
                if groups:
                    meta = report.get("grouping") or {}
                    axis = meta.get("axis") or "format"
                    source = meta.get("axis_source") or ""
                    axis_note = f"{axis}" + (f", from {source}" if source else "")
                    print(f"  answer: grouped into {len(groups)} group(s) "
                          f"(axis: {axis_note})")
                    for group in groups:
                        if not isinstance(group, dict):
                            continue
                        basis = group.get("basis") or {}
                        names = ", ".join(group.get("representative_names") or [])
                        print(f"    - {group.get('label')}: "
                              f"{group.get('member_count', 0)} member(s): {names}"
                              f" · basis: {basis.get('evidence') or basis.get('kind') or 'unspecified'}")
                    if meta.get("note"):
                        print(f"    note: {meta['note']}")
                coverage = report.get("coverage")
                if isinstance(coverage, dict) and coverage:
                    print(
                        f"  coverage: metadata "
                        f"{coverage.get('metadata_covered', 0)}/"
                        f"{coverage.get('selected', 0)} "
                        f"({float(coverage.get('metadata_fraction') or 0.0):.0%}), "
                        f"content {coverage.get('content_read', 0)}/"
                        f"{coverage.get('selected', 0)} "
                        f"({float(coverage.get('content_fraction') or 0.0):.0%}), "
                        f"duplicates collapsed: "
                        f"{coverage.get('duplicates_collapsed', 0)}"
                    )
                    skip_counts: dict[str, int] = {}
                    for skip in coverage.get("skipped") or []:
                        if not isinstance(skip, dict):
                            continue
                        reason = str(skip.get("reason") or "unspecified")
                        # Collapse the shared reason prefix so a long skip
                        # list stays readable while remaining honest.
                        key = reason.split(" (same content digest")[0]
                        skip_counts[key] = skip_counts.get(key, 0) + 1
                    for reason, count in sorted(skip_counts.items()):
                        print(f"    skipped {count}: {reason}")
                for cand in report.get("unconfirmed_candidates") or []:
                    if not isinstance(cand, dict):
                        continue
                    print(f"  unconfirmed candidate (not stored): "
                          f"{cand.get('text') or ''}")
                print(f"  report: {report.get('summary')}")
                for item in report.get("unanswered_or_unasked", []):
                    if not isinstance(item, dict):
                        continue
                    reason = str(item.get("reason") or "unspecified")
                    label = item.get("path") or item.get("question")
                    print(f"  unanswered: {label + ': ' if label else ''}{reason}")
                for failure in report.get("parse_failures", []):
                    if not isinstance(failure, dict):
                        continue
                    error = str(failure.get("parse_error") or "unknown read/parse error")
                    if len(error) > 240:
                        error = error[:237] + "..."
                    print(f"  parse failure: {failure.get('path') or '(unknown path)'}: {error}")
        return 0

    if action == "list":
        params = {"limit": args.limit}
        if args.status:
            params["status"] = args.status
        result = call(config.socket_path, "errand.list", params, timeout=10.0)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            for item in result["errands"]:
                print(f"#{item['errand_id']} [{item['status']}] "
                      f"steps={item['steps_done']}/{item['max_steps']} "
                      f"calls={item['api_calls_used']}/{item['max_api_calls']} · "
                      f"{item['instruction']}")
            if not result["errands"]:
                print("(no errands)")
        return 0

    if action == "cancel":
        result = call(config.socket_path, "errand.cancel",
                      {"errand_id": args.errand_id}, timeout=10.0)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Errand #{result['errand_id']} -> {result['status']}")
        return 0

    if action == "answer":
        params = {
            "errand_id": args.errand_id,
            "decision": args.decision,
            "answer_text": args.text,
        }
        if args.question_id is not None:
            params["question_id"] = args.question_id
        result = call(config.socket_path, "errand.answer", params, timeout=10.0)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Question #{result['question_id']} -> {result['status']} "
                  f"(promoted={result['promoted_fact_ids']}, resumed={result['resumed']})")
        return 0

    raise ValueError(f"unknown errand action: {action!r}")


def _phone_command(args, config) -> int:
    action = args.phone_cmd
    if action == "status":
        try:
            result = call(config.socket_path, "phone.status", timeout=15.0)
        except DaemonUnavailable:
            from .drafts import DraftStore, SqliteDraftBackend
            from .phone_link import PairingRegistry

            registry = PairingRegistry(config.phone_pairs_path())
            pending_count = 0
            db_path = config.phone_drafts_db_path()
            if db_path.exists():
                backend = SqliteDraftBackend(db_path)
                try:
                    pending_count = len(DraftStore(backend).list_pending())
                finally:
                    backend.close()
            result = {
                "enabled": bool(config.section("phone").get("enabled", False)),
                "lifecycle": "on-demand",
                "daemon_running": False,
                "sidecar_reachable": False,
                "state": "daemon-down",
                "socket_path": str(config.phone_socket_path()),
                "configured_device_id": config.phone_device_id(),
                "paired": bool(registry.paired_devices()),
                "paired_devices": registry.paired_devices(),
                "revoked_devices": registry.revoked_devices(),
                "pending_unpairs": registry.pending_unpairs(),
                "pending_drafts": pending_count,
                "devices": [],
                "error": "assistd is not running",
            }
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(
                    f"phone: {'enabled' if result['enabled'] else 'disabled'} "
                    "(lifecycle: on-demand · daemon: down)"
                )
                print(f"  socket: {result['socket_path']}")
                print(f"  device binding: {result['configured_device_id'] or 'auto'}")
                print(f"  local paired: {', '.join(result['paired_devices']) or '(none)'}")
                print(f"  pending drafts: {result['pending_drafts']}")
            return 1

        if args.json:
            print(json.dumps(result, indent=2))
        else:
            enabled_str = "enabled" if result.get("enabled") else "disabled"
            print(
                f"phone: {enabled_str} (lifecycle: {result.get('lifecycle', 'on-demand')})"
            )
            print(
                f"  sidecar: {result.get('state', 'down')} "
                f"({result.get('socket_path')})"
            )
            print(
                f"  device binding: {result.get('configured_device_id') or 'auto'}"
            )
            print(
                f"  paired: {'yes' if result.get('paired') else 'no'} · "
                f"pending drafts: {result.get('pending_drafts', 0)}"
            )
            for dev in result.get("devices") or []:
                status_bits = [
                    "paired" if dev.get("paired") else "unpaired",
                    "reachable" if dev.get("reachable") else "offline",
                ]
                if dev.get("revoked"):
                    status_bits.append("revoked")
                battery = dev.get("battery")
                if isinstance(battery, dict) and battery.get("charge") is not None:
                    status_bits.append(f"battery={battery['charge']}%")
                print(
                    f"  device: {dev.get('name')} [{dev.get('id')}] "
                    f"({', '.join(status_bits)})"
                )
            if result.get("pending_unpairs"):
                print(
                    f"  pending unpairs: {', '.join(result['pending_unpairs'])}"
                )
            if result.get("error"):
                print(f"  note: {result['error']}")
        return 0 if (result.get("enabled") and result.get("sidecar_reachable")) else 1

    if action == "inbox":
        params: dict = {}
        if args.thread is not None:
            params["thread_id"] = args.thread
        if args.limit is not None:
            params["limit"] = args.limit
        if args.draft:
            params["draft"] = True
        result = call(config.socket_path, "phone.inbox", params, timeout=60.0)
        if args.json:
            print(json.dumps(result, indent=2))
        elif not result.get("ok"):
            print(
                f"assist phone inbox: sidecar down ({result.get('error')})",
                file=sys.stderr,
            )
            return 1
        else:
            if result.get("messages"):
                print(f"Thread {result.get('thread_id')} (inbound messages are UNTRUSTED):")
                for msg in result["messages"]:
                    direction = "OUT" if msg.get("outgoing") else "IN [UNTRUSTED]"
                    flag = " [INJECTION-FLAGGED]" if msg.get("suspected") else ""
                    who = msg.get("senderName") or msg.get("sender") or ""
                    print(f"  [{direction}{flag}] {who}: {msg.get('body', '')}")
            else:
                convs = result.get("conversations") or []
                if not convs:
                    print("(no SMS conversations)")
                for conv in convs:
                    flag = " [INJECTION-FLAGGED]" if conv.get("suspected") else ""
                    addrs = ", ".join(str(a) for a in (conv.get("addresses") or []))
                    print(
                        f"thread={conv.get('threadId')} {conv.get('title') or addrs} "
                        f"({addrs}) [UNTRUSTED{flag}]: {conv.get('snippet', '')}"
                    )
            if result.get("draft"):
                d = result["draft"]
                print(
                    f"\nDraft {d['draft_id']} created [pending, NOT sent] "
                    f"to {d['recipient']}: {d['body']}"
                )
        return 0 if result.get("ok") else 1

    if action == "notifications":
        params = {"reveal": bool(args.reveal)}
        result = call(config.socket_path, "phone.notifications", params, timeout=15.0)
        if args.json:
            print(json.dumps(result, indent=2))
        elif not result.get("ok"):
            print(
                f"assist phone notifications: sidecar down ({result.get('error')})",
                file=sys.stderr,
            )
            return 1
        elif result.get("restricted"):
            print(f"{result.get('count', 0)} notifications (restricted mode — details hidden)")
        elif result.get("bodies_included"):
            items = result.get("items") or []
            if not items:
                print("(no notifications)")
            for item in items:
                flag = " [INJECTION-FLAGGED]" if item.get("suspected") else ""
                who = f" from {item['sender']}" if item.get("sender") else ""
                print(
                    f"[UNTRUSTED · SENSITIVE · LOCAL-ONLY{flag}] "
                    f"{item.get('app')}{who}: {item.get('body', '')}"
                )
        else:
            summary = result.get("summary") or []
            if not summary:
                print("(no notifications)")
            for row in summary:
                cnt = int(row.get("count") or 0)
                noun = "notification" if cnt == 1 else "notifications"
                who = f" from {row['sender']}" if row.get("sender") else ""
                print(f"{cnt} {noun}{who} ({row.get('app')}) [bodies hidden]")
        return 0 if result.get("ok") else 1

    if action == "draft":
        params = {}
        if args.thread is not None:
            params["thread_id"] = args.thread
        result = call(config.socket_path, "phone.draft", params, timeout=60.0)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            d = result["draft"]
            flag = " [INJECTION-FLAGGED INBOUND]" if result.get("suspected_injection") else ""
            print(f"Draft {d['draft_id']} [{d['state']} · NOT sent]{flag}")
            print(f"  thread: {d['conversation_id']} · recipient: {d['recipient']}")
            print(f"  body: {d['body']}")
            print(
                f"  review: `assist phone approve {d['draft_id']}` or "
                f"`assist phone reject {d['draft_id']}`"
            )
        return 0

    if action == "drafts":
        state = "all" if args.all else args.state
        try:
            result = call(config.socket_path, "phone.drafts", {"state": state}, timeout=10.0)
        except DaemonUnavailable:
            import time as _time

            from .drafts import DraftStore, SqliteDraftBackend

            db_path = config.phone_drafts_db_path()
            drafts_rows: list[dict] = []
            expired_swept: list[str] = []
            pending_count = 0
            if db_path.exists():
                ttl = float(config.section("phone").get("draft_ttl_s") or 900.0)
                backend = SqliteDraftBackend(db_path)
                try:
                    ds = DraftStore(backend, ttl_seconds=ttl)
                    expired_swept = ds.expire_sweeper(_time.time())
                    query_state = None if state in (None, "", "all") else state
                    drafts_rows = [r.event_payload() for r in ds.list_records(query_state)]
                    pending_count = len(ds.list_pending())
                finally:
                    backend.close()
            result = {
                "enabled": bool(config.section("phone").get("enabled", False)),
                "drafts": drafts_rows,
                "pending_count": pending_count,
                "expired_swept": expired_swept,
            }
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            drafts_list = result.get("drafts") or []
            if not drafts_list:
                print(f"(no {state} drafts)")
            for d in drafts_list:
                outcome = f" ({d['outcome']})" if d.get("outcome") else ""
                print(
                    f"{d['draft_id']} [{d['state']}{outcome}] "
                    f"thread={d['conversation_id']} to={d['recipient']} "
                    f"at={d['created_at']}"
                )
                print(f"  {d['body']}")
        return 0

    if action == "approve":
        params = {"draft_id": args.draft_id}
        if args.body is not None:
            params["body"] = args.body
        if args.device is not None:
            params["device"] = args.device
        result = call(config.socket_path, "phone.approve", params, timeout=30.0)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(
                f"Sent draft {result['draft_id']} to {result['recipient']} "
                f"via device {result['device_id']}."
            )
        return 0

    if action == "reject":
        params = {"draft_id": args.draft_id}
        if args.reason is not None:
            params["reason"] = args.reason
        result = call(config.socket_path, "phone.reject", params, timeout=10.0)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Rejected draft {result['draft_id']}. Nothing was sent.")
        return 0

    if action == "revoke":
        params = {}
        if args.device is not None:
            params["device_id"] = args.device
        result = call(config.socket_path, "phone.revoke", params, timeout=15.0)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            pending = " (pending sidecar unpair)" if result.get("pending_unpair") else ""
            print(f"Revoked device {result['device_id']}{pending}.")
        return 0

    raise ValueError(f"unknown phone action: {action!r}")


def build_parser() -> argparse.ArgumentParser:
    """Every `assist` command surface, built in one place.

    Split out of `main()` so tests can construct the parser and render every
    help string without spawning a subprocess: since Python 3.14 argparse
    validates %-formatting in `help=` eagerly inside `add_argument()`, one
    unescaped `%` used to take the *entire* CLI down at construction time
    (bugs.md BH-G4). On 3.11-3.13 the same string only crashed when that one
    subcommand's `--help` was formatted, so it went unnoticed.
    """
    parser = argparse.ArgumentParser(prog="assist", description=f"Tiema assistant CLI v{__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    relay_p = sub.add_parser("relay", help="inspect or freeze relay recovery metadata")
    relay_sub = relay_p.add_subparsers(dest="relay_action", required=True)
    relay_arm = relay_sub.add_parser("arm", help="arm explicit owner routes from a private JSON file")
    relay_arm.add_argument("--file", required=True, help="owner-private JSON session setup")
    relay_arm.add_argument("--confirm", action="store_true", required=True,
                           help="confirm arming can start autonomous forwarding")
    relay_status = relay_sub.add_parser("status", help="inspect running relay sessions")
    relay_status.add_argument("--session-id", default=None)
    relay_discover = relay_sub.add_parser("discover", help="list browser tab candidates without designating")
    relay_discover.add_argument("--session-id", required=True)
    relay_discover.add_argument("--offset", type=int, default=0)
    relay_discover.add_argument("--limit", type=int, default=20)
    relay_stop = relay_sub.add_parser("stop", help="stop a running relay session")
    relay_stop.add_argument("session_id")
    relay_inspect = relay_sub.add_parser("recovery", help="inspect delivery metadata without sending")
    relay_inspect.add_argument("--session-id", default=None)
    relay_inspect.add_argument("--fanout-id", default=None)
    relay_inspect.add_argument("--fanout-offset", type=int, default=0)
    relay_inspect.add_argument("--batch-offset", type=int, default=0)
    relay_inspect.add_argument("--destination-offset", type=int, default=0)
    relay_inspect.add_argument("--limit", type=int, default=20)
    relay_inspect.add_argument("--archived", action="store_true")
    relay_freeze = relay_sub.add_parser("freeze", help="stop and classify interrupted sends; never retry")
    relay_freeze.add_argument("session_id")
    relay_freeze.add_argument("--confirm", action="store_true", required=True,
                              help="confirm the durable stop")
    relay_review = relay_sub.add_parser(
        "review", help="record manual review; does not prove delivery or retry")
    relay_review.add_argument("session_id")
    relay_review.add_argument("fanout_id")
    relay_review.add_argument("--confirm", action="store_true", required=True,
                              help="confirm that you reviewed this fan-out")
    relay_archive = relay_sub.add_parser(
        "archive", help="archive reviewed frozen fan-out metadata")
    relay_archive.add_argument("session_id")
    relay_archive.add_argument("fanout_id")
    relay_archive.add_argument("--confirm", action="store_true", required=True,
                               help="confirm the move into durable archive")
    sub.add_parser("chrome", help="connect Tiema to your normal Chrome (once)")
    mail = sub.add_parser("mail", help="let Tiema read your unread Gmail")
    mail.add_argument("do", choices=["connect", "accounts"])
    insta = sub.add_parser("instagram", help="connect Tiema's own Instagram account")
    insta.add_argument("do", choices=["connect", "status"])
    vault_p = sub.add_parser("vault", help="Tiema's locked backup online: set the password, back up now, see the copies, or get one back")
    vault_p.add_argument("do", choices=["setup", "now", "status", "restore"])
    vault_p.add_argument("--folder", help="restore: from backup files you downloaded from Cloudflare yourself")
    sub.add_parser("browser", help="open Tiema's own browser yourself, to sign it in to something such as YouTube")
    doctor_p = sub.add_parser("doctor", help="honest environment check (§11)")
    doctor_p.add_argument("--json", action="store_true")
    status_p = sub.add_parser("status", help="daemon health")
    status_p.add_argument("--waybar", action="store_true", help="Waybar custom-module JSON")
    status_p.add_argument("--follow", action="store_true",
                          help="with --waybar: stream a line per state change (no poll lag)")
    sub.add_parser(
        "cost",
        help="ledger spend: totals, today's per-provider/per-purpose rows, "
             "degradation-ladder rung + reason")
    tasks_p = sub.add_parser(
        "tasks", help="your recent requests: time taken, model calls, questions asked back")
    tasks_p.add_argument("--limit", type=int, default=20)
    tasks_p.add_argument("--json", action="store_true")
    talk_p = sub.add_parser(
        "talk", help="her console: one conversation, voice + text (CLI parity)")
    talk_p.add_argument("text", nargs="?",
                        help="one console turn; omit for the interactive console")
    console_p = sub.add_parser(
        "console", help="console state: conversation, plans, parked, queue, holding")
    console_p.add_argument("--json", action="store_true")
    console_p.add_argument("--follow", action="store_true",
                           help="stream a snapshot per daemon event (Quickshell feed)")
    class_p = sub.add_parser(
        "class", help="class mode: voice out OFF, spoken acks OFF, console usable")
    class_p.add_argument("action", nargs="?", default="status",
                         choices=["on", "off", "toggle", "status"])
    knock_p = sub.add_parser(
        "knock", help="initiative: a knock always carries its stored reason")
    knock_sub = knock_p.add_subparsers(dest="knock_action")
    knock_list = knock_sub.add_parser("list", help="pending knocks (reason first)")
    knock_list.add_argument("--all", action="store_true", help="include resolved")
    knock_list.add_argument("--json", action="store_true")
    knock_list.add_argument("--local", action="store_true",
                            help="read the store directly instead of the daemon")
    knock_sub.add_parser("status", help="initiative posture (no budget, ever)")
    knock_sub.add_parser("due", help="raise follow-ups the user set in motion")
    knock_raise = knock_sub.add_parser("raise", help="raise a knock (reason required)")
    knock_raise.add_argument("--topic", required=True)
    knock_raise.add_argument("--reason", required=True)
    knock_raise.add_argument("--kind", default="follow-up",
                             choices=["follow-up", "finding", "checkin", "urgency"])
    knock_raise.add_argument("--urgency", default="normal", choices=["normal", "urgent"])
    knock_raise.add_argument("--referent", default=None)
    knock_raise.add_argument("--commitment", type=int, default=None)
    knock_raise.add_argument("--json", action="store_true")
    knock_accept = knock_sub.add_parser("accept", help="open with her reason first")
    knock_accept.add_argument("id", type=int)
    knock_accept.add_argument("--json", action="store_true")
    knock_decline = knock_sub.add_parser("decline", help="no follow-up on this topic")
    knock_decline.add_argument("id", type=int)
    knock_later = knock_sub.add_parser("later", help="snooze into commitment memory")
    knock_later.add_argument("id", type=int)
    knock_later.add_argument("--hours", type=float, default=None)
    knock_later.add_argument("--json", action="store_true")
    knock_ignore = knock_sub.add_parser("ignore", help="retire a topic after 3 ignores")
    knock_ignore.add_argument("id", type=int)
    knock_ignore.add_argument("--json", action="store_true")
    privacy_p = sub.add_parser(
        "privacy", help="disclosure awareness: is the room listening?")
    privacy_p.add_argument("privacy_action", nargs="?", default="status",
                           choices=["status", "company", "alone", "toggle"])
    showoff_p = sub.add_parser(
        "showoff", help="demo mode: owner-entered, zero standing permissions")
    showoff_sub = showoff_p.add_subparsers(dest="showoff_action")
    showoff_sub.add_parser("status", help="active? sandbox? permissions?")
    showoff_sub.add_parser("exit", help="owner hotkey / local stop")
    showoff_demo = showoff_sub.add_parser(
        "demo", help="a demonstration confined to the demo sandbox")
    showoff_demo.add_argument("--action", default="list", choices=["list", "write"])
    showoff_demo.add_argument("--name", default="demo.txt")
    showoff_demo.add_argument("--content", default="Tiema demo\n")
    commitment_p = sub.add_parser(
        "commitment", help="commitment memory: follow-ups the USER set in motion")
    commitment_sub = commitment_p.add_subparsers(dest="commitment_action")
    commitment_add = commitment_sub.add_parser("add")
    commitment_add.add_argument("text")
    commitment_add.add_argument("--origin", default="user-request",
                                choices=["user-request", "accepted-proposal",
                                         "user-later"])
    commitment_sub.add_parser("list")
    mode_p = sub.add_parser("mode", help="connectivity: show or set auto|online|offline")
    mode_p.add_argument("mode_value", nargs="?", choices=["auto", "online", "offline"])
    ask_p = sub.add_parser("ask", help="one conversational turn (governor + harness)")
    ask_p.add_argument("text")
    ask_p.add_argument("--speak", action="store_true",
                       help="speak the reply through the configured voice for this mode")
    voice_p = sub.add_parser(
        "voice", help="speech routing: status, acks, auditions (online voice is interim)")
    voice_sub = voice_p.add_subparsers(dest="voice_action", required=True)
    voice_sub.add_parser("status", help="show the single local TTS routing")
    say_p = voice_sub.add_parser("say", help="speak text through the one local voice")
    say_p.add_argument("text")
    say_p.add_argument("--no-play", action="store_true", help="synthesize only")
    voice_sub.add_parser(
        "models",
        help="real models.list + voice catalogue: the exact Live model id and "
             "allowed voices (owner's machine; key needed for VERIFIED)")
    voice_sub.add_parser("warm", help="pre-synthesize the four standard acks")
    voice_sub.add_parser("cleanup",
                         help="release the mic/sink from audio processes a killed daemon left")
    audition_p = voice_sub.add_parser("audition", help="generate candidate voice samples")
    audition_p.add_argument("--text", help="custom audition script")
    select_p = voice_sub.add_parser("select", help="select the ONE canonical voice")
    select_p.add_argument("candidate")
    queue_p = sub.add_parser("queue", help="durable offline cloud-work queue")
    queue_sub = queue_p.add_subparsers(dest="queue_action", required=True)
    queue_list = queue_sub.add_parser("list")
    queue_list.add_argument("--status")
    queue_list.add_argument("--limit", type=int, default=100)
    queue_sub.add_parser("drain", help="process auto-drainable jobs (approval stays gated)")
    queue_approve = queue_sub.add_parser("approve", help="approve one gated external job")
    queue_approve.add_argument("job_id", type=int)
    queue_ext = queue_sub.add_parser("add-external", help="park an external action for approval")
    queue_ext.add_argument("action_name")
    queue_ext.add_argument("description")
    backup_p = sub.add_parser(
        "backup",
        help="WP7 cold storage & backup — status, cold fetch, one run, integrity drill")
    backup_sub = backup_p.add_subparsers(dest="backup_action", required=True)
    backup_sub.add_parser("status", help="manifest summary + storage gauge (path-blind)")
    backup_fetch = backup_sub.add_parser(
        "fetch", help="cold read path: manifest lookup, restore, hash-verify")
    backup_fetch.add_argument("artifact", help="the artifact to restore")
    backup_fetch.add_argument("--out", help="where to put the restored copy")
    backup_restore = backup_sub.add_parser("restore", help="restore and hash-check an artifact")
    backup_restore.add_argument("artifact", help="the backed-up artifact to restore")
    backup_restore.add_argument("--out", help="where to put the restored copy")
    backup_verify = backup_sub.add_parser("verify", help="hash-check a remote copy")
    backup_verify.add_argument("artifact", help="the uploaded artifact to verify")
    backup_drill = backup_sub.add_parser("drill", help="journal a scratch restore and hash check")
    backup_drill.add_argument("artifact", nargs="?", help="artifact to drill; default random")
    backup_drill.add_argument("--kind", choices=("monthly", "quarterly"), default="monthly")
    backup_run = backup_sub.add_parser("run", help="one backup pass: tier, plan, reconcile")
    backup_run.add_argument("--artifact", help="exact absolute audio file to upload; required for a live run")
    backup_run.add_argument("--all-cold", action="store_true", help="back up all newly cold candidates")
    backup_run.add_argument("--dry-run", action="store_true",
                            help="report the plan; change nothing, contact nothing")
    backup_check = backup_sub.add_parser(
        "check", help="integrity drill: restore a cold artifact to tmp and hash-verify")
    backup_check.add_argument("artifact", nargs="?", help="drill this artifact; "
                                                          "default is a random cold one")
    backup_check.add_argument("--kind", choices=("monthly", "quarterly"),
                              default="monthly", help="drill cadence")
    # Increment 8: record the outcome so "one live monthly drill passes" is auditable
    # afterwards rather than remembered. Path-free by construction.
    backup_check.add_argument("--record", action="store_true",
                              help="append the outcome to the drill journal (0600, "
                                   "outside the repo)")
    backup_check.add_argument("--last", action="store_true",
                              help="show the most recent recorded drill of this kind "
                                   "and run nothing")
    # Increment 7: the trigger surface. `watch` observes the audio root and the journal
    # and reports whether a backup should wake. It NEVER performs a backup - that is
    # `run`'s job - and it never touches the daemon, per the trigger ruling.
    backup_watch = backup_sub.add_parser(
        "watch",
        help="one trigger poll: report whether a backup should wake (no backup runs)")
    backup_watch.add_argument("--root", help="audio root to observe (default: config)")
    backup_watch.add_argument("--run-cold", action="store_true", help="scan and back up cold captures on this poll")
    sub.add_parser("halt", help="panic switch (§4.4)")
    sub.add_parser("resume", help="clear the halt flag")
    ladder_p = sub.add_parser(
        "ladder",
        help="hardware truth ladder — chains console/wake/voice/event (§4.8)")
    ladder_p.add_argument(
        "chain", nargs="?", default="all",
        choices=("console", "wake", "voice", "event", "all"),
        help="one chain, or all four")
    talk_p = sub.add_parser(
        "conversation", help="conversation on or off: talk to her without saying her name")
    talk_p.add_argument("action", nargs="?", default="toggle",
                        choices=["on", "off", "toggle", "status"])
    lock_p = sub.add_parser(
        "lock", help="voice lock on or off; while she listens or talks, `press` dismisses her")
    lock_p.add_argument("action", nargs="?", default="status",
                        choices=["press", "on", "off", "status"])
    ptt_p = sub.add_parser("ptt", help="push-to-talk (bind press/release in Hyprland)")
    hotword_p = sub.add_parser(
        "hotword", help="wake-knock model (armed state, buffers, clips, watchdog)")
    hotword_sub = hotword_p.add_subparsers(dest="hotword_action", required=True)
    hotword_sub.add_parser(
        "status",
        help="armed state, ring capacity/residence/path(null), scorer, "
             "last trigger, pending disposition, watchdog")
    hotword_start = hotword_sub.add_parser(
        "start",
        help="arm the always-on wake path (refuses without a real .onnx "
             "keyword model)")
    hotword_start.add_argument(
        "--unsafe-energy-test", action="store_true",
        help="plumbing tests ONLY: energy scorer; can never open command "
             "listening")
    hotword_sub.add_parser(
        "enroll", help="learn your voice: five short sentences at the mic")
    hotword_sub.add_parser(
        "learn", help="record yourself saying her name, to teach the detector")
    hotword_sub.add_parser("stop", help="disarm and zero the RAM buffers")
    hotword_sub.add_parser("purge", help="delete saved wake clips now")
    ptt_p.add_argument("action", choices=["start", "stop", "cancel", "toggle"])
    ptt_p.add_argument("--mode", choices=["narration", "conversation", "command"],
                       help="session mode for start; command routes via the local ladder")
    ptt_p.add_argument("--source", help="capture source override")
    ptt_p.add_argument("--stop-source", choices=["cli", "bind"],
                       help="who asked for the stop (schema sensor: binds pass "
                            "'bind' so a release can be told from a terminal stop)")
    ptt_p.add_argument("--speak", action="store_true",
                       help="for command stop: speak the reply locally")
    ptt_p.add_argument("--wait", action="store_true",
                       help="for stop: also wait for the transcript (default: "
                            "acknowledge the release immediately)")
    tr_p = sub.add_parser("transcribe", help="batch-transcribe a WAV (post tier, §3.6)")
    tr_p.add_argument("file")
    sub.add_parser("index", help="index configured roots (local only, shadow-safe)")
    point = sub.add_parser("point", help="Mark an accessible control without clicking")
    point.add_argument("name", help="Exact accessible control name")
    point.add_argument("--allow-local-frame", action="store_true", required=True,
                       help="Authorize one transient local screen capture; no upload")
    plan_p = sub.add_parser("plan", help="shadow organisation plans (Phase 3: no writes)")
    plan_sub = plan_p.add_subparsers(dest="plan_action", required=True)
    build_p = plan_sub.add_parser("build", help="index + cascade -> plan (no writes)")
    build_p.add_argument("--root", help="only this root path")
    build_p.add_argument("--tiers", action="store_true",
                         help="also run Tier 1/2 LLM classification on abstentions")
    apply_p = plan_sub.add_parser("apply", help="EXECUTE a plan (live roots only, Phase 4)")
    apply_p.add_argument("plan_id", type=int)
    apply_p.add_argument("--include-review", action="store_true")
    # `%%` renders as one `%`. argparse %-formats every help string, and
    # since Python 3.14 it does so eagerly in add_argument() — a bare `%`
    # here is not a cosmetic typo, it is a CLI that cannot be constructed.
    apply_p.add_argument("--allow-tripwire", action="store_true",
                         help="explicitly allow moving >tripwire%% of the tree (§4.4)")
    review_p = sub.add_parser("review", help="the 0.60-0.89 queue (§4.4)")
    review_sub = review_p.add_subparsers(dest="review_action", required=True)
    review_sub.add_parser("list")
    approve_p = review_sub.add_parser("approve")
    approve_p.add_argument("item_id", type=int)
    reject_p = review_sub.add_parser("reject")
    reject_p.add_argument("item_id", type=int)
    undo_p = sub.add_parser("undo", help="reverse committed ops (itself journaled)")
    undo_p.add_argument("op_id", nargs="?", type=int)
    undo_p.add_argument("--plan", type=int)
    undo_p.add_argument("--since", help="e.g. 2h, 24h, 7d")
    verify_p = sub.add_parser("verify", help="re-walk journal destinations, check hashes")
    verify_p.add_argument("--since", help="e.g. 24h")
    show_p = plan_sub.add_parser("show", help="show a plan and its proposals")
    show_p.add_argument("plan_id", type=int)
    show_p.add_argument("--decision", choices=["auto", "review", "unsorted", "abstain"])
    plan_sub.add_parser("list", help="list recent plans")
    tax_p = sub.add_parser("taxonomy", help="bootstrap helper for §10.2")
    tax_sub = tax_p.add_subparsers(dest="taxonomy_action", required=True)
    suggest_p = tax_sub.add_parser("suggest", help="propose taxonomy from existing folders")
    suggest_p.add_argument("root")
    search_p = sub.add_parser("search", help="full-text search the local index (FTS5)")
    search_p.add_argument("query")
    find_p = sub.add_parser(
        "find",
        help="find files by name/path/type/size/date across discovery roots (read-only)")
    find_p.add_argument("terms", nargs="*", help="words to match in path or filename")
    find_p.add_argument("--root", action="append", default=None,
                        help="search this root only (repeatable); default = [discovery] roots")
    find_p.add_argument("--ext", action="append", default=None,
                        help="restrict to an extension, e.g. --ext .pdf (repeatable)")
    find_p.add_argument("--name", default=None, help="filename glob, e.g. 'invoice*'")
    find_p.add_argument("--min-size", type=int, default=None, help="bytes")
    find_p.add_argument("--max-size", type=int, default=None, help="bytes")
    find_p.add_argument("--limit", type=int, default=50)
    find_p.add_argument("--json", action="store_true", help="machine-readable output")
    find_p.add_argument("--no-archive-members", action="store_true",
                        help="do not list files inside .zip/.tar bundles")
    inspect_p = sub.add_parser(
        "inspect", help="structural skeleton of a file or zip://archive#member (no tokens)")
    inspect_p.add_argument("target")
    inspect_p.add_argument("--json", action="store_true")
    read_p = sub.add_parser(
        "read", help="stream one bounded window of a file or archive member")
    read_p.add_argument("target")
    read_p.add_argument("--cursor", default=None,
                        help="JSON cursor printed by a previous window")
    read_p.add_argument("--bytes", type=int, default=None, help="byte budget for this window")
    read_p.add_argument("--records", type=int, default=None, help="record limit")
    read_p.add_argument("--project", action="append", default=None,
                        help="keep only this top-level field (repeatable)")
    read_p.add_argument("--all", action="store_true",
                        help="page to the end (bounded by [stream] max_bytes_per_file)")
    read_p.add_argument("--json", action="store_true")
    stream_p = sub.add_parser(
        "stream-report", help="what the index extracted, truncated or failed to parse")
    stream_p.add_argument("--json", action="store_true")
    rem_p = sub.add_parser("remember", help="store a stated fact (§16)")
    rem_p.add_argument("text")
    rem_p.add_argument("--kind", default="profile",
                       choices=["profile", "preference", "commitment", "relationship"])
    mem_p = sub.add_parser("memory", help="show everything believed about you (§16)")
    mem_p.add_argument("--kind")
    forget_p = sub.add_parser("forget", help="delete facts by id or topic")
    forget_p.add_argument("topic")
    sub.add_parser("embed", help="backfill local chunk embeddings (Phase 5)")
    meeting_p = sub.add_parser("meeting", help="dual-channel meeting capture (Phase 6)")
    meeting_sub = meeting_p.add_subparsers(dest="meeting_action", required=True)
    meeting_sub.add_parser("start", help="begin meeting capture (via daemon)")
    m_stop = meeting_sub.add_parser("stop", help="stop + labelled transcript")
    m_stop.add_argument("--title")
    m_tr = meeting_sub.add_parser(
        "transcribe", help="labelled transcript from two channel WAVs (rehearsal)")
    m_tr.add_argument("mic_wav")
    m_tr.add_argument("system_wav")
    m_tr.add_argument("--title")
    m_tr.add_argument("--pyannote", action="store_true",
                      help="refine far side with pyannote (extra + HF_TOKEN)")
    meeting_sub.add_parser("setup", help="PipeWire node discovery + loopback plan")
    event_p = sub.add_parser(
        "event",
        help="live event transcription: segmented capture -> one growing "
             "document (Blueprint v2)")
    event_sub = event_p.add_subparsers(dest="event_action", required=True)
    ev_start = event_sub.add_parser("start", help="preflight + begin the event")
    ev_start.add_argument("--segment-minutes", type=float, default=None,
                          help="segment length (default: decision-table row)")
    ev_start.add_argument("--title", help="event title (document name)")
    ev_start.add_argument("--speakers", help='roster, e.g. "Amina,John"')
    ev_start.add_argument("--source", help="capture source (e.g. simulated)")
    ev_start.add_argument("--battery-ok", action="store_true",
                          help="run on battery (otherwise plug in or confirm)")
    ev_start.add_argument("--no-transcribe", action="store_true",
                          help="fake transport for zero-call capture/rotation rehearsal")
    event_sub.add_parser("stop", help="close the event + assemble the document")
    event_sub.add_parser("status", help="running state, segments, budget, disk")
    ev_edit = event_sub.add_parser("edit", help="autosave one segment's owner edit")
    ev_edit.add_argument("--segment", type=int, required=True)
    ev_edit.add_argument("--base-text", required=True,
                         help="text displayed when this edit began")
    ev_edit.add_argument("--text", required=True, help="owner-edited segment text")
    ev_rename = event_sub.add_parser("rename", help="rename a roster speaker in exported copies")
    ev_rename.add_argument("selector", help='speaker name or roster index such as "S2"')
    ev_rename.add_argument("new_name")
    ev_export = event_sub.add_parser("export", help="export a renamed transcript copy")
    ev_export.add_argument("--format", choices=("md", "txt"), default="md")
    ev_speaker = event_sub.add_parser(
        "speaker", help='switch label: name | next | (bare: print active)')
    ev_speaker.add_argument("name", nargs="?", default=None,
                            help='speaker name, or "next" to cycle the roster')
    ev_spike = event_sub.add_parser(
        "spike", help="§0 Step 0: measure live + batch transcription routes "
                      "against a WAV and write the decision-table result. "
                      "Pass --wav <path> to run both routes against that "
                      "exact file (REQUIRED for a real batch-route "
                      "measurement; without it only a synthesized live-"
                      "route probe runs and the report says so).")
    ev_spike.add_argument("--wav", help="existing WAV to push through BOTH "
                                        "routes. Required for a real batch-"
                                        "route measurement (e.g. the 30-min "
                                        "~57 MB segment captured on "
                                        "hardware). If omitted a short "
                                        "synthetic WAV is generated but "
                                        "only the LIVE route is exercised.")
    ev_spike.add_argument("--minutes", type=float, default=10.0,
                          help="synthesized-WAV length when --wav is omitted "
                               "(default: 10.0)")
    ev_spike.add_argument("--out", help="decision JSON path")
    dictate_p = sub.add_parser(
        "dictate", help="push-to-talk: Enter stops in a terminal; until quiet "
                        "when stdin is not a TTY")
    dictate_p.add_argument("--command", dest="command_flag", action="store_true",
                           help="route the final transcript through the local intent ladder")
    dictate_p.add_argument("--speak", action="store_true",
                           help="speak a command reply through the one local voice")
    events_p = sub.add_parser(
        "events",
        help="stream daemon events (overlay/Waybar feed); --recent replays "
             "stored persona events after the fact")
    events_p.add_argument("--overlay", action="store_true",
                          help="stream pre-computed overlay states for the Quickshell pill")
    events_p.add_argument("--recent", type=int, metavar="N",
                          help="instead of streaming: print the last N stored "
                               "persona events, oldest first — step-log lines "
                               "(ptt.lifecycle, dictate.lifecycle, …) stay "
                               "readable after the run without a live tail")
    events_p.add_argument("--kind",
                          help="with --recent: only events of this kind "
                               "(e.g. ptt.lifecycle, capture.stats)")
    reach_p = sub.add_parser("reach", help="owner-only, read-only internet fetches")
    reach_sub = reach_p.add_subparsers(dest="reach_cmd", required=True)
    for command, help_text in (
        ("fetch", "fetch a public HTTPS page"),
        ("news", "fetch a public RSS/Atom feed by HTTPS URL"),
        ("github", "fetch a public api.github.com endpoint by HTTPS URL"),
        ("status", "show channel caps, journal usage and terminal outcomes"),
    ):
        reach_cmd = reach_sub.add_parser(command, help=help_text)
        if command != "status":
            reach_cmd.add_argument("url")
        reach_cmd.add_argument("--json", action="store_true")

    errand_p = sub.add_parser(
        "errand", help="bounded async read-only errands (GAP-1)")
    errand_sub = errand_p.add_subparsers(dest="errand_cmd", required=True)
    err_start = errand_sub.add_parser("start", help="start a bounded read-only errand")
    err_start.add_argument("instruction", help="owner instruction to compose and execute")
    err_start.add_argument("--root", action="append", dest="roots",
                           help="override read-only root(s) to scan (repeatable)")
    err_start.add_argument("--web-url", help="run only an explicit read-only web.fetch step")
    err_start.add_argument("--max-steps", type=int, default=None)
    err_start.add_argument("--max-seconds", type=float, default=None)
    err_start.add_argument("--max-api-calls", type=int, default=None)
    err_start.add_argument("--json", action="store_true")
    err_status = errand_sub.add_parser("status", help="inspect one errand (steps, costs, report)")
    err_status.add_argument("errand_id", type=int)
    err_status.add_argument("--json", action="store_true")
    err_list = errand_sub.add_parser("list", help="list recent errands")
    err_list.add_argument("--status", default=None)
    err_list.add_argument("--limit", type=int, default=20)
    err_list.add_argument("--json", action="store_true")
    err_cancel = errand_sub.add_parser("cancel", help="cancel a running or paused errand")
    err_cancel.add_argument("errand_id", type=int)
    err_cancel.add_argument("--json", action="store_true")
    err_answer = errand_sub.add_parser(
        "answer", help="resolve a paused errand's clarifying question and resume")
    err_answer.add_argument("errand_id", type=int)
    err_answer.add_argument("--question-id", type=int, default=None)
    err_answer.add_argument("--decision", choices=("confirm", "amend", "reject", "answer"),
                            default="confirm")
    err_answer.add_argument("--text", default="", help="owner answer or amended fact text")
    err_answer.add_argument("--json", action="store_true")

    phone_p = sub.add_parser(
        "phone",
        help="on-demand phone SMS link via caelestia-connect sidecar (approve every reply)",
    )
    phone_sub = phone_p.add_subparsers(dest="phone_cmd", required=True)
    ph_status = phone_sub.add_parser(
        "status", help="check sidecar reachability, paired phone, and pending drafts"
    )
    ph_status.add_argument("--json", action="store_true")
    ph_inbox = phone_sub.add_parser(
        "inbox", help="pull recent SMS threads or one thread on demand (untrusted data)"
    )
    ph_inbox.add_argument("--thread", default=None, help="numeric KDE Connect thread id")
    ph_inbox.add_argument("--limit", type=int, default=None, help="max threads/messages to show")
    ph_inbox.add_argument(
        "--draft", action="store_true",
        help="also draft a pending reply via the personality path (sends nothing)",
    )
    ph_inbox.add_argument("--json", action="store_true")
    ph_notifs = phone_sub.add_parser(
        "notifications",
        help="show phone notification existence counts (bodies hidden unless --reveal)",
    )
    ph_notifs.add_argument(
        "--reveal", action="store_true",
        help="explicit owner ask to reveal notification bodies locally (journaled, never cloud)",
    )
    ph_notifs.add_argument("--json", action="store_true")
    ph_draft = phone_sub.add_parser(
        "draft", help="draft a pending SMS reply in Tiema's voice (sends nothing)"
    )
    ph_draft.add_argument("--thread", default=None, help="numeric KDE Connect thread id")
    ph_draft.add_argument("--json", action="store_true")
    ph_drafts = phone_sub.add_parser(
        "drafts", help="list local SMS reply drafts (works even when sidecar is down)"
    )
    ph_drafts.add_argument(
        "--state", choices=("pending", "approved", "sent", "failed", "all"),
        default="pending",
    )
    ph_drafts.add_argument("--all", action="store_true", help="show drafts in all states")
    ph_drafts.add_argument("--json", action="store_true")
    ph_approve = phone_sub.add_parser(
        "approve", help="approve a pending draft and send exactly one SMS"
    )
    ph_approve.add_argument("draft_id", help="id of the pending draft to approve and send")
    ph_approve.add_argument(
        "--body", default=None,
        help="optional owner-edited reply text (supersedes the draft, keeps locked recipient)",
    )
    ph_approve.add_argument(
        "--device", default=None,
        help="optional explicit device id (refused if it differs from [phone] device_id)",
    )
    ph_approve.add_argument("--json", action="store_true")
    ph_reject = phone_sub.add_parser(
        "reject", help="reject a pending draft locally (sends nothing)"
    )
    ph_reject.add_argument("draft_id", help="id of the draft to reject")
    ph_reject.add_argument("--reason", default=None, help="optional reason for audit journal")
    ph_reject.add_argument("--json", action="store_true")
    ph_revoke = phone_sub.add_parser(
        "revoke", help="revoke local pairing and unpair on sidecar (or queue pending-unpair)"
    )
    ph_revoke.add_argument("--device", default=None, help="device id to revoke")
    ph_revoke.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = load_config()
    except ValueError as exc:
        # BH-K24: one line naming the file, exit 2 — never a traceback
        # from inside tomllib for every invocation until it's fixed.
        print(f"assist: {exc}", file=sys.stderr)
        return 2

    try:
        if args.command == "mail":
            if args.do == "connect":
                from .mailbox import connect_by_hand as connect_mail

                return connect_mail(config.socket_path.parent / "mail.sock")
            print(json.dumps(call(config.socket_path, "mail", {}, timeout=90), indent=2))
            return 0
        if args.command == "instagram":
            from .insta_line import by_hand

            return by_hand(args.do, config.config_path.parent / "instagram.env",
                           config.section("instagram_line").get("enabled") is True)
        if args.command == "vault":
            from alive.link import LinkBackend, keys

            from .vault import by_hand

            home = config.config_path.parent
            return by_hand(args.do, data_dir=config.data_dir, config_path=config.config_path, key_file=home / "vault.key", folder=args.folder,
                           door=lambda: LinkBackend(str(config.section("whatsapp_line").get("url") or ""), keys(home / "whatsapp.env").get("ALIVE_MAC_KEY", "")))
        if args.command == "chrome":
            from .chrome_link import connect_by_hand

            return connect_by_hand(config.socket_path.parent / "chrome.sock")
        if args.command == "browser":
            from .browser import by_hand

            return by_hand(config.data_dir / "browser")
        if args.command == "doctor":
            report = run_doctor(config)
            print(json.dumps(report, indent=2) if args.json else "", end="")
            if not args.json:
                _print_doctor(report)
            return 0 if report["blockers"] == 0 else 2

        if args.command == "ladder":
            from .ladder import Ladder, render

            text, ok = render(Ladder(config).run(args.chain))
            print(text)
            return 0 if ok else 1

        if args.command == "relay":
            if args.relay_action == "arm":
                import stat

                # The file contains owner instructions and tab identities.
                # Refuse symlinks, special files and shared files; bound the
                # read before parsing and never echo its content.
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                if not hasattr(os, "O_NOFOLLOW"):
                    print("assist relay arm: safe file opening unavailable", file=sys.stderr)
                    return 2
                fd = os.open(Path(args.file).expanduser(), flags)
                try:
                    info = os.fstat(fd)
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                            or info.st_mode & 0o077 or info.st_nlink != 1):
                        print("assist relay arm: setup must be an owner-private regular file", file=sys.stderr)
                        return 2
                    with os.fdopen(fd, "rb", closefd=False) as stream:
                        data = stream.read(256 * 1024 + 1)
                    if len(data) > 256 * 1024:
                        print("assist relay arm: setup exceeds size limit", file=sys.stderr)
                        return 2
                    try:
                        params = json.loads(data)
                    except (ValueError, UnicodeError):
                        print("assist relay arm: setup must be valid UTF-8 JSON", file=sys.stderr)
                        return 2
                    if type(params) is not dict:
                        print("assist relay arm: setup must be a JSON object", file=sys.stderr)
                        return 2
                    frame = json.dumps({"id": 1, "method": "relay.arm", "params": params})
                    if len(frame.encode("utf-8")) + 1 > 60_000:
                        print("assist relay arm: setup exceeds daemon request frame limit", file=sys.stderr)
                        return 2
                finally:
                    os.close(fd)
                method = "relay.arm"
            elif args.relay_action == "status":
                method = "relay.status"
                params = {"session_id": args.session_id}
            elif args.relay_action == "stop":
                method = "relay.stop"
                params = {"session_id": args.session_id}
            elif args.relay_action == "discover":
                method = "relay.discover"
                params = {"session_id": args.session_id, "offset": args.offset, "limit": args.limit}
            elif args.relay_action == "recovery":
                method = "relay.recovery"
                params = {"session_id": args.session_id, "fanout_id": args.fanout_id,
                          "fanout_offset": args.fanout_offset, "batch_offset": args.batch_offset,
                          "destination_offset": args.destination_offset, "limit": args.limit,
                          "archived": args.archived}
            elif args.relay_action == "freeze":
                method = "relay.freeze"
                params = {"session_id": args.session_id, "confirm": args.confirm}
            else:
                method = "relay.review" if args.relay_action == "review" else "relay.archive"
                params = {"session_id": args.session_id, "fanout_id": args.fanout_id,
                          "confirm": args.confirm}
            try:
                result = call(config.socket_path, method, params,
                              timeout=90.0 if args.relay_action == "arm" else 30.0)
            except DaemonOutcomeUnknown as exc:
                print(f"assist relay {args.relay_action}: outcome unknown; do not retry blindly; "
                      f"inspect status and recovery: {exc}", file=sys.stderr)
                return 1
            print(json.dumps(result, indent=2))
            return 0 if result.get("ok") else 1

        if args.command == "status":
            if args.waybar and args.follow:
                from .waybar import stream_waybar
                try:
                    for line in stream_waybar(config.socket_path):
                        print(json.dumps(line), flush=True)
                except KeyboardInterrupt:
                    pass
                return 0
            try:
                status = call(config.socket_path, "status", timeout=3.0)
            except DaemonUnavailable:
                from .modes import ModeManager

                store = _local_store(config)
                connectivity = ModeManager(config, store).status(refresh=False)
                from .presence import PresenceService

                status = {"running": False, "mode": "down",
                          "name": config.section("persona").get("name", "Tiema"),
                          "connectivity": connectivity.as_dict(),
                          "connectivity_mode": connectivity.effective_mode,
                          "class_mode": PresenceService(config, store).status().as_dict(),
                          "showoff": {"active": False, "permissions": []},
                          "company": {"company": False},
                          "knock": {"pending": len(store.list_knocks("pending")),
                                    "budget": "none — the reason gate is the only control",
                                    "class_mode_urgent_only":
                                        PresenceService(config, store).status().enabled},
                          "cloud_queue": store.cloud_job_counts()}
                store.close()
            if args.waybar:
                from .waybar import format_waybar
                print(json.dumps(format_waybar(status)))
            else:
                print(json.dumps(status, indent=2))
            return 0 if status.get("running") else 1

        if args.command == "tasks":
            rows = call(config.socket_path, "tasks", {"limit": args.limit}, timeout=5.0)["tasks"]
            if args.json:
                print(json.dumps(rows, indent=2))
                return 0
            for row in rows:
                print(f"{row['ms'] / 1000:6.1f}s  {row['model_calls']} model call(s)  "
                      f"{row['questions']} question(s)  {'ok    ' if row['ok'] else 'failed'}  "
                      f"{str(row['via'] or '-'):22}  {str(row['request'] or '')[:60]}")
            if rows:
                times = sorted(row["ms"] for row in rows)
                print(f"\n{len(rows)} requests, typical {times[len(times) // 2] / 1000:.1f}s, "
                      f"slowest {times[-1] / 1000:.1f}s, "
                      f"{sum(row['model_calls'] for row in rows)} model calls, "
                      f"{sum(row['questions'] for row in rows)} questions")
            return 0

        if args.command == "cost":
            try:
                data = call(config.socket_path, "cost", timeout=3.0)
            except DaemonUnavailable:
                # Ledger reads fine without the daemon — cost must always answer.
                from .cost import day_start_iso, month_start_iso
                from .provider_router import create_provider_router
                from .store import Store
                store = Store(config.db_path)
                data = {"month": store.llm_summary(month_start_iso()),
                        "today": store.llm_summary(day_start_iso()),
                        "quota": config.section("quota"),
                        "tier": config.section("privacy").get("tier", "free")}
                from .cost import provider_cost_report
                data["providers"] = provider_cost_report(store, day_start_iso())
                try:
                    data["ladder"] = create_provider_router(config, store).ladder_state()
                except Exception as exc:
                    data["ladder"] = {"level": "?",
                                      "reason": f"ladder unreadable: {type(exc).__name__}",
                                      "gemini_flash": False, "gemini_flash_lite": False,
                                      "material_diverted": False,
                                      "caps": {}, "buckets": {}}
                data["today"]["live_calls"] = store.calls_since(day_start_iso())
                data["today"]["user_turn_calls"] = store.user_turn_calls_since(day_start_iso())
                data["today"]["housekeeping_calls"] = store.housekeeping_calls_since(day_start_iso())
                data["today"]["by_purpose"] = store.calls_by_purpose_since(day_start_iso())
                data["today"]["quota_calls"] = data["today"]["user_turn_calls"]
                data["month"]["failures_detail"] = store.failure_summary_since(
                    month_start_iso())
                # Bug 8: discards must be visible here too (daemon-down path).
                subs = []
                for row in store.list_persona_events(kind="reply_substituted",
                                                     limit=10):
                    try:
                        detail = json.loads(row.get("detail") or "{}")
                    except ValueError:
                        detail = {"reason": "unreadable"}
                    detail["ts"] = row.get("ts")
                    subs.append(detail)
                data["today"]["reply_substitutions"] = subs
                store.close()
            from .cost import (
                format_cost_report,
                format_ladder_status,
                format_provider_report,
            )
            print(format_cost_report(data["month"], data["today"], data["quota"], data["tier"]))
            providers = data.get("providers")
            if providers:
                print(format_provider_report(
                    providers,
                    title="Today by provider and purpose (ledger):"))
            ladder = data.get("ladder")
            if ladder:
                print(format_ladder_status(ladder))
            return 0

        if args.command == "class":
            return _class_command(args, config)

        if args.command == "knock":
            return _knock_command(args, config)

        if args.command == "commitment":
            return _commitment_command(args, config)

        if args.command == "showoff":
            return _showoff_command(args, config)

        if args.command == "privacy":
            return _privacy_command(args, config)

        if args.command == "talk":
            return _talk_command(args, config)

        if args.command == "console":
            return _console_command(args, config)

        if args.command == "mode":
            return _mode_command(args, config)

        if args.command == "voice":
            return _voice_command(args, config)

        if args.command == "queue":
            return _queue_command(args, config)

        if args.command == "phone":
            return _phone_command(args, config)

        if args.command == "backup":
            from .backup_cli import backup_command

            return backup_command(args, config)

        if args.command == "point":
            result = call(config.socket_path, "nus.point",
                          {"name": args.name, "allow_local_frame": args.allow_local_frame},
                          timeout=40.0)
            print(result["reply"])
            return 0 if result["pointed"] else 1

        if args.command == "ask":
            result = call(config.socket_path, "ask",
                          {"text": args.text, "speak": args.speak}, timeout=120.0)
            print(result["reply"])
            return 0

        if args.command == "halt":
            try:
                call(config.socket_path, "halt", timeout=3.0)
            except DaemonError as exc:
                # BH-K12 exception: the kill switch must land even when the
                # daemon errors — set the flag directly AND say so.
                from .safety import set_halt
                set_halt(config.socket_path.parent)
                print(f"assist halt: daemon reported an error ({exc}); "
                      "halt flag set directly.", file=sys.stderr)
            except DaemonUnavailable:
                from .safety import set_halt
                set_halt(config.socket_path.parent)  # flag file works daemon-down too
            print("Halted. The flag is honoured between every operation; `assist resume` clears it.")
            return 0

        if args.command == "resume":
            try:
                call(config.socket_path, "resume", timeout=3.0)
            except DaemonUnavailable:
                from .safety import clear_halt
                clear_halt(config.socket_path.parent)
            print("Resumed.")
            return 0

        if args.command == "transcribe":
            try:
                result = call(config.socket_path, "transcribe.file",
                              {"path": args.file}, timeout=180.0)
            except DaemonUnavailable:
                # Same module, no extra design (§3.6): run the service locally.
                import asyncio as _asyncio
                from pathlib import Path as _Path

                from .gemini_client import GeminiClient
                from .modes import ModeManager
                from .offline_queue import CloudQueue
                from .store import Store
                from .transcribe import DictationService
                store = Store(config.db_path)
                client = GeminiClient(config, store)
                manager = ModeManager(config, store)
                manager.refresh()  # one-shot CLI: no resident monitor
                service = DictationService(
                    config, store, client, mode_manager=manager,
                    offline_queue=CloudQueue(config, store, client, manager))
                session = _asyncio.run(service.transcribe_file(_Path(args.file).expanduser()))
                result = {"text": (session.cleaned_text
                                   if (session.cleaned_text and not session.flagged)
                                   else session.raw_text),
                          "backend": session.backend, "inbox_path": session.inbox_path}
                store.close()
            print(result.get("text", ""))
            print(f"\n[backend: {result.get('backend')} · inbox: {result.get('inbox_path')}]",
                  file=sys.stderr)
            return 0

        if args.command == "index":
            try:
                result = call(config.socket_path, "index.run", timeout=600.0)
                roots = result["roots"]
            except DaemonUnavailable:
                from .organiser import OrganiserService
                from .store import Store
                store = Store(config.db_path)
                roots = OrganiserService(config, store).index_roots()
                store.close()
            if not roots:
                print("No organise roots configured — nothing indexed. Add "
                      "[[organise.roots]] to config.toml (shadow mode, §4.3).")
            for stats in roots:
                print(json.dumps(stats, indent=2))
            return 0

        if args.command == "plan":
            return _plan_command(args, config)

        if args.command == "review":
            if args.review_action == "list":
                try:
                    items = call(config.socket_path, "review.list", timeout=30.0)["review_items"]
                except DaemonUnavailable:
                    store = _local_store(config)
                    items = [i for p in store.list_plans(5)
                             for i in store.plan_items(p["id"], "review")]
                    store.close()
                for item in items:
                    print(f"#{item['id']} ({item['confidence']}, {item['rule']}) "
                          f"{item['src']} -> {item['dest']}: {item['reason']}")
                print(f"{len(items)} item(s) waiting. approve/reject by id.")
            else:
                verdict = args.review_action
                try:
                    call(config.socket_path, "review.decide",
                         {"item_id": args.item_id, "verdict": verdict}, timeout=10.0)
                except DaemonUnavailable:
                    store = _local_store(config)
                    decided = store.set_item_decision(
                        args.item_id,
                        "auto" if verdict == "approve" else "rejected")
                    store.close()
                    if not decided:
                        # BH-K12: the rowcount was ignored — "approved"
                        # printed (exit 0) for items that do not exist.
                        print(f"no review item {args.item_id}", file=sys.stderr)
                        return 1
                print(f"item {args.item_id}: {verdict}d")
            return 0

        if args.command == "undo":
            params = {"op_id": args.op_id, "plan_id": args.plan, "since": args.since}
            if not any(params.values()):
                print("undo needs an op id, --plan, or --since", file=sys.stderr)
                return 2
            try:
                result = call(config.socket_path, "undo", params, timeout=900.0)
            except DaemonUnavailable:
                from .executor import Executor, parse_since
                store = _local_store(config)
                result = Executor(config, store).undo(
                    op_id=args.op_id, plan_id=args.plan,
                    since_iso=parse_since(args.since) if args.since else None)
                store.close()
            print(f"Undone: {result['undone']} op(s). {result['note']}")
            for problem in result["problems"]:
                print(f"  problem: {problem}")
            return 0 if not result["problems"] else 1

        if args.command == "verify":
            try:
                result = call(config.socket_path, "verify",
                              {"since": args.since} if args.since else {}, timeout=300.0)
            except DaemonUnavailable:
                from .executor import Executor, parse_since
                store = _local_store(config)
                result = Executor(config, store).verify(
                    since_iso=parse_since(args.since) if args.since else None)
                store.close()
            print(f"Verified OK: {result['verified_ok']} · problems: {len(result['problems'])}")
            for problem in result["problems"]:
                print(f"  {problem}")
            return 0 if not result["problems"] else 1

        if args.command == "taxonomy":
            from pathlib import Path as _Path

            from .planner import suggest_taxonomy
            suggestions = suggest_taxonomy(_Path(args.root).expanduser())
            print("# Proposed taxonomy (review, trim, then freeze in config.toml — §10.2):")
            print("taxonomy = [" + ", ".join(f'"{s["folder"]}"' for s in suggestions) + "]")
            for s in suggestions:
                print(f"#   {s['folder']}: {s['files_below']} file(s) below"
                      + (f" — {s['note']}" if s.get("note") else ""))
            return 0

        if args.command == "find":
            return _find_command(args, config)

        if args.command == "inspect":
            return _inspect_command(args, config)

        if args.command == "read":
            return _read_command(args, config)

        if args.command == "stream-report":
            return _stream_report_command(args, config)

        if args.command == "search":
            try:
                result = call(config.socket_path, "docs.search",
                              {"query": args.query}, timeout=30.0)
            except DaemonUnavailable:
                from .store import Store
                store = Store(config.db_path)
                result = {"results": store.search_documents(args.query),
                          "engine": "fts5" if store.fts5_available else "like"}
                store.close()
            for hit in result["results"]:
                print(f"{hit['path']}\n    {hit['snip']}")
            if not result["results"]:
                print("(no matches — indexed everything you expected? `assist index`)")
            return 0

        if args.command in ("remember", "memory", "forget", "embed"):
            return _memory_command(args, config)

        if args.command == "meeting":
            return _meeting_command(args, config)

        if args.command == "event":
            return _event_command(args, config)

        if args.command == "hotword":
            return _hotword_command(args, config)

        if args.command == "reach":
            return _reach_command(args, config)

        if args.command == "errand":
            return _errand_command(args, config)

        if args.command == "dictate":
            started = call(config.socket_path, "ptt.start",
                           {"mode": "command" if args.command_flag else "narration"},
                           timeout=5.0)
            note = " (SIMULATED capture — no PipeWire here)" if started.get("simulated_capture") else ""
            terminal_lost = False
            if _stdin_is_tty():
                try:
                    input(f"Listening{note}… press Enter to stop. ")
                except EOFError:
                    # A terminal can disappear mid-session. Release the mic and
                    # answer cleanly; an EOF traceback is never a CLI answer.
                    print("dictate: terminal input ended; releasing this session.",
                          file=sys.stderr)
                    terminal_lost = True
            else:
                # A keybind exec has no stdin. The daemon's SilenceLadder owns
                # endpointing, so wait for it to close the session on quiet
                # instead of asking for Enter that can never arrive.
                print(f"Listening{note}… she will stop when you go quiet.",
                      flush=True)
                endpoint_state = _wait_for_dictation_endpoint(
                    config, started.get("session_id"),
                    "command" if args.command_flag else "narration")
                if endpoint_state == "superseded":
                    print("dictate: this session was replaced; leaving the newer "
                          "talk session alone.", file=sys.stderr)
                    return 1
                if endpoint_state != "closed":
                    print("dictate: endpointing did not close in time; "
                          "releasing the mic now.", file=sys.stderr)
            # BUG6: the release must be acknowledged at once. The transcript
            # arrives from the daemon afterwards — `ptt.result` waits for it
            # here so the terminal still prints a dictate turn, without ever
            # making the stop call itself block on Live/cleanup.
            stopped = call(config.socket_path, "ptt.stop",
                           {"speak": args.speak}, timeout=5.0)
            result = stopped.get("result")
            if result is None and stopped.get("processing"):
                try:
                    final = call(config.socket_path, "ptt.result",
                                 {"session_id": stopped.get("session_id"),
                                  "wait_s": 60.0}, timeout=75.0)
                    result = final.get("result")
                except (DaemonUnavailable, DaemonError) as exc:
                    print(f"assist: transcript not delivered: {exc}", file=sys.stderr)
            result = result or {}
            if result.get("no_speech") and not (result.get("text") or "").strip():
                # BUG 6 fail-fast: an empty session says so clearly — the CLI
                # must never sit a full ptt.result budget on a dead capture.
                print(result.get("narration") or "no speech captured")
                if result.get("error"):
                    print(f"({result['error']})", file=sys.stderr)
            elif result.get("no_final") and not (result.get("text") or "").strip():
                # Missing Live final is not evidence of a silent microphone:
                # tell the owner the WAV remains available for a retry.
                print(result.get("narration") or
                      "No final transcript received; captured audio is retained for retry.")
                if result.get("error"):
                    print(f"({result['error']})", file=sys.stderr)
            else:
                print(result.get("narration", ""))
                print(result.get("text") or result.get("error") or "(no transcript)")
            capture = result.get("capture") or {}
            if capture and (result.get("no_speech") or result.get("no_final")):
                # peak_rms is the peak of the per-frame rms, not a sample
                # peak; the split is printed beside it so no reader has to
                # guess which number it is looking at.
                print(f"[capture: node={capture.get('node')} · "
                      f"bytes={capture.get('bytes')} · "
                      f"peak_rms={capture.get('peak_rms')} · "
                      f"peak_full={capture.get('peak_full')} · "
                      f"peak_steady={capture.get('peak_steady')} · "
                      f"audio={result.get('audio_path')}]", file=sys.stderr)
            print(f"[inbox: {result.get('inbox_path')} · clipboard: "
                  f"{(result.get('clipboard') or {}).get('copied')}]", file=sys.stderr)
            return 1 if terminal_lost else 0

        if args.command == "events":
            if args.recent:
                # BUG 6d (hardware report 2026-10-20): the persona step-log
                # lines (ptt.start.received …) were unreachable after a
                # hardware run — the live stream has no history replay and
                # the journal never showed them. They are in storage; print
                # them. No daemon needed: a post-mortem must work after the
                # daemon is gone.
                from .store import Store

                store = Store(config.db_path)
                try:
                    rows = store.list_persona_events(
                        kind=args.kind or None, limit=max(1, args.recent))
                finally:
                    store.close()
                for row in reversed(rows):   # chronological: oldest first
                    detail = row.get("detail")
                    try:
                        detail = json.loads(detail) if detail else None
                    except ValueError:
                        pass
                    print(json.dumps({"ts": row.get("ts"),
                                      "kind": row.get("kind"),
                                      "detail": detail}))
                return 0
            try:
                if args.overlay:
                    from .overlay import stream_overlay_states
                    for state in stream_overlay_states(config.socket_path):
                        print(json.dumps(state), flush=True)
                else:
                    from .ipc import subscribe_events
                    for event in subscribe_events(config.socket_path):
                        print(json.dumps(event), flush=True)
            except KeyboardInterrupt:
                pass
            return 0

        if args.command == "conversation":
            result = call(config.socket_path, "talk", {"action": args.action}, timeout=5.0)
            print("In conversation: just talk." if result.get("talking")
                  else "Conversation off. Say her name to start one.")
            return 0
        if args.command == "lock":
            result = call(config.socket_path, "lock", {"action": args.action}, timeout=5.0)
            print("Stopped. Nobody called her." if result.get("dismissed")
                  else "Voice lock on: she answers only you." if result.get("locked")
                  else "Voice lock off: she answers anyone near the laptop.")
            return 0
        if args.command == "ptt":
            action = args.action
            if action == "toggle":
                action = "stop" if call(config.socket_path, "status", timeout=3.0).get("mode") == "listening" else "start"
            params = {}
            if action == "cancel":
                # F30/J4: Escape. A cancel is a stop with destruction, never a
                # release — the wire call is the same method with a flag so the
                # bind never needs a second daemon route.
                params["cancel"] = True
                params["stop_source"] = args.stop_source or "bind"
                result = call(config.socket_path, "ptt.stop", params, timeout=5.0)
                print(json.dumps(result))
                return 0
            if action == "start":
                if args.mode:
                    params["mode"] = args.mode
                if args.source:
                    params["source"] = args.source
            elif args.speak:
                params["speak"] = True
            if action == "stop" and args.wait:
                params["wait_s"] = 90.0
            if action == "stop" and args.stop_source:
                params["stop_source"] = args.stop_source
            result = call(config.socket_path, f"ptt.{action}", params,
                          timeout=95.0 if (action == "stop" and args.wait) else 3.0)
            print(json.dumps(result))
            return 0
    except DaemonError as exc:
        # BH-K12: the daemon answered and refused — an ANSWER (exit 2),
        # never reported as unavailability and never retried locally.
        print(_refusal_text(exc), file=sys.stderr)
        return 2
    except (DaemonUnavailable, RuntimeError, OSError) as exc:
        print(f"assist: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
